/* eslint-disable @typescript-eslint/no-explicit-any */
import { createHash, randomUUID } from 'crypto';
import { promises as fs, statSync } from 'fs';
import { basename, extname, isAbsolute, join, relative, resolve } from 'path';

import makeWASocket, {
  DisconnectReason,
  downloadMediaMessage,
  fetchLatestBaileysVersion,
  fetchLatestWaWebVersion,
  makeCacheableSignalKeyStore,
  normalizeMessageContent,
  WAMessageStubType,
  useMultiFileAuthState,
} from '@whiskeysockets/baileys';
import { Boom } from '@hapi/boom';
import pino from 'pino';
import qrcode from 'qrcode-terminal';

import { validHistoryMentions, createEventEnvelope, deriveEditSignalIdentity, deriveProviderEventIdentity, MAX_BRIDGE_FRAME_BYTES, MEDIA_METADATA_FIELDS, type BridgeForwardResult, type BridgePollResult } from './protocol.js';
import {
  defaultMessageReferenceDir,
  MessageReferenceStore,
} from './message_reference_store.js';
import { defaultPollReferenceFile, PollReferenceStore, type PollResults } from './poll_reference_store.js';
import { ConnectBudget, classifyWhatsAppDisconnect, defaultConnectBudgetFile, type BudgetHold } from './connect_budget.js';

const VERSION = '0.2.0';
const INBOUND_DEDUPE_TTL_MS = 20 * 60_000;
const INBOUND_DEDUPE_MAX = 5_000;
const INBOUND_DEDUPE_CLEANUP_INTERVAL_MS = 30_000;
const INBOUND_QUOTE_TTL_MS = 20 * 60_000;
const INBOUND_QUOTE_MAX = 2_000;
const INBOUND_QUOTE_CLEANUP_INTERVAL_MS = 30_000;
const OUTBOUND_SELF_FILTER_TTL_MS = 10 * 60_000;
const OUTBOUND_SELF_FILTER_MAX = 5_000;
const OUTBOUND_SELF_FILTER_CLEANUP_INTERVAL_MS = 30_000;
const INBOUND_IMAGE_RETRY_DELAYS_MS = [250, 500, 1000];
const QUOTED_IMAGE_MAX_BYTES = 20 * 1024 * 1024;
const MENTION_TOKEN_PATTERN = /@([0-9]{5,})/g;
export const FALLBACK_WHATSAPP_WEB_VERSION: [number, number, number] = [2, 3000, 1056685290];
const WHATSAPP_BROWSER: [string, string, string] = ['Yeoman', 'Chrome', '145.0.0'];
const MEMBERSHIP_CORRELATION_TTL_MS = 30_000;
const MEMBERSHIP_CORRELATION_MAX = 256;
const MEMBERSHIP_STUB_ACTIONS = new Map<number, string>([
  [WAMessageStubType.GROUP_PARTICIPANT_ADD, 'add'],
  [WAMessageStubType.GROUP_PARTICIPANT_INVITE, 'add'],
  [WAMessageStubType.GROUP_PARTICIPANT_REMOVE, 'remove'],
  [WAMessageStubType.GROUP_PARTICIPANT_LEAVE, 'remove'],
  [WAMessageStubType.GROUP_PARTICIPANT_PROMOTE, 'promote'],
  [WAMessageStubType.GROUP_PARTICIPANT_DEMOTE, 'demote'],
  [WAMessageStubType.GROUP_PARTICIPANT_CHANGE_NUMBER, 'modify'],
]);
type MembershipParticipant = { lid?: string; phoneJid?: string };

export interface InboundMedia {
  kind: 'image' | 'video' | 'audio' | 'document' | 'sticker';
  mimeType?: string;
  fileName?: string;
  path?: string;
  ref?: string;
  bytes?: number;
  sha256?: string;
  hash?: string;
}

export interface InboundMessageV2 {
  messageId: string;
  chatJid: string;
  participantJid: string;
  senderId: string;
  senderPhoneJid?: string;
  lidConflict?: boolean;
  senderName?: string;
  isGroup: boolean;
  text: string;
  timestamp: number;
  mentionedJids: string[];
  mentionedBot: boolean;
  replyToBot: boolean;
  replyToMessageId?: string;
  replyToParticipantJid?: string;
  replyToText?: string;
  replyToMedia?: InboundMedia;
  media?: InboundMedia;
  observationOnly?: boolean;
  observationType?: string;
  targetMessageId?: string;
  encryptedEdit?: Record<string, unknown>;
}

export interface WhatsAppHealth {
  connected: boolean;
  running: boolean;
  reconnectAttempts: number;
  lastDisconnectStatus?: number;
  lastError?: string;
  lastMessageAt?: number;
  droppedInboundDuplicates: number;
  dedupeCacheSize: number;
  hold?: BudgetHold;
  attemptsLastHour?: number;
  attemptsLastDay?: number;
}

export interface SendMediaInput {
  to: string;
  mediaUrl?: string;
  mediaBase64?: string;
  mediaPath?: string;
  mimeType?: string;
  fileName?: string;
  caption?: string;
  replyToMessageId?: string;
  mentions?: string[];
  historyMentionsResolved?: boolean;
  clientMessageId?: string;
  asSticker?: boolean;
}

type WhatsAppVersionResult = {
  version: [number, number, number];
  isLatest?: boolean;
  error?: unknown;
};

/**
 * WhatsApp refuses logins (status 405) from clients that announce a Web version it
 * has retired. The live service worker is the authority; Baileys' published file can
 * lag it by days, so it is only the second source, and the constant is the last.
 */
export async function resolveWhatsAppWebVersion(
  sources: Array<() => Promise<WhatsAppVersionResult>> = [
    fetchLatestWaWebVersion as () => Promise<WhatsAppVersionResult>,
    fetchLatestBaileysVersion as () => Promise<WhatsAppVersionResult>,
  ],
): Promise<[number, number, number]> {
  for (const fetchVersion of sources) {
    try {
      const latest = await fetchVersion();
      if (latest.error === undefined) {
        return latest.version;
      }
      console.warn(`WhatsApp Web version source failed: ${safeErrorMessage(latest.error)}`);
    } catch (err) {
      console.warn(`WhatsApp Web version source failed: ${safeErrorMessage(err)}`);
    }
  }
  console.warn('No WhatsApp Web version source answered; using fallback');
  return FALLBACK_WHATSAPP_WEB_VERSION;
}

export interface SendPollInput {
  to: string;
  question: string;
  options: string[];
  maxSelections?: number;
  clientMessageId?: string;
}

export interface ReactInput {
  chatJid: string;
  messageId: string;
  emoji: string;
  participantJid?: string;
  fromMe?: boolean;
  clientMessageId?: string;
}

export interface DeleteMessageInput {
  chatJid: string;
  messageId: string;
}

export interface ForwardMessageInput {
  to: string;
  sourceChatJid: string;
  sourceMessageId: string;
  clientMessageId?: string;
}

export type PresenceState = 'available' | 'unavailable' | 'composing' | 'paused' | 'recording';

export interface PresenceUpdateInput {
  state: PresenceState;
  chatJid?: string;
}

export interface WhatsAppClientOptions {
  authDir: string;
  /** Persisted connect budget; defaults under YEOMAN_HOME/data/ops. */
  connectBudgetFile?: string;
  messageReferenceDir?: string;
  messageReferenceRetentionMs?: number;
  messageReferenceMaxEntries?: number;
  messageReferenceMaxRecordBytes?: number;
  pollReferenceFile?: string;
  mediaIncomingDir?: string;
  mediaOutgoingDir?: string;
  persistInboundAudio?: boolean;
  persistInboundVideo?: boolean;
  persistInboundSticker?: boolean;
  persistInboundDocument?: boolean;
  acceptFromMe?: boolean;
  readReceipts?: boolean;
  accountId?: string;
  onMessage: (msg: InboundMessageV2) => void | Promise<void>;
  /** Journal evidence from the provider, including membership changes and rosters. */
  onSignal?: (
    kind: 'edit' | 'delete' | 'reaction' | 'receipt' | 'membership_change' | 'membership_snapshot' | 'group_subject' | 'group_description',
    payload: Record<string, unknown>,
  ) => void | Promise<void>;
  onQR: (qr: string) => void;
  onStatus: (status: string, detail?: Record<string, unknown>) => void;
  onError: (error: string) => void;
}

function nowMs(): number {
  return Date.now();
}

export function shouldIgnoreFromMeInbound(
  fromMe: boolean,
  acceptFromMe: boolean | undefined,
  sentByBridge: boolean,
): boolean {
  if (!fromMe) return false;
  if (!acceptFromMe) return true;
  return sentByBridge;
}

function normalizeJid(jidRaw: string): string {
  const trimmed = (jidRaw || '').trim();
  if (!trimmed) return '';
  const [leftRaw, right = ''] = trimmed.split('@', 2);
  const left = (leftRaw || '').split(':', 1)[0] || '';
  return right ? `${left}@${right}` : left;
}

/** Stub parameters are JSON-encoded GroupParticipants in the pinned Baileys version. */
function membershipParticipant(value: unknown, alternate?: unknown): MembershipParticipant {
  let decoded: any = value;
  if (typeof value === 'string' && value.startsWith('{')) {
    try { decoded = JSON.parse(value); } catch { return {}; }
  }
  const result: MembershipParticipant = {};
  for (const candidate of [
    typeof decoded === 'string' ? decoded : decoded?.id,
    decoded?.lid, decoded?.phoneNumber, alternate,
  ]) {
    if (typeof candidate !== 'string' || candidate.length > 128) continue;
    const jid = normalizeJid(candidate);
    if (/^[0-9]+@lid$/.test(jid)) result.lid = jid;
    else if (/^[0-9]+@s\.whatsapp\.net$/.test(jid)) result.phoneJid = jid;
  }
  return result;
}

function membershipParticipants(values: unknown): MembershipParticipant[] | undefined {
  if (!Array.isArray(values) || values.length === 0) return undefined;
  const participants = values.map((value) => membershipParticipant(value));
  // A malformed member must never turn into a partially described change.
  return participants.every((participant) => participant.lid || participant.phoneJid) ? participants : undefined;
}

function jidUserToken(jidRaw: string): string {
  const normalized = normalizeJid(jidRaw);
  return normalized.split('@', 1)[0] || '';
}

function normalizeMentions(values: string[] | undefined): string[] | undefined {
  if (!Array.isArray(values) || values.length === 0) return undefined;
  const seen = new Set<string>();
  const mentions: string[] = [];
  for (const value of values) {
    const normalized = normalizeJid(String(value || ''));
    if (!normalized || seen.has(normalized)) continue;
    seen.add(normalized);
    mentions.push(normalized);
  }
  return mentions.length > 0 ? mentions : undefined;
}

export function resolveParticipantJid(msg: any, remoteJidRaw: string, isGroup: boolean): string {
  if (!isGroup) {
    // In 1:1 chats, contextInfo.participant can point to quoted-message author,
    // so it must never be used to determine the current sender.
    return normalizeJid(remoteJidRaw);
  }
  const participantJidRaw = msg?.key?.participant || msg?.participant || remoteJidRaw;
  return normalizeJid(String(participantJidRaw || ''));
}

/** Longest a message waits for the previous message of its chat before it is handled. */
export const INBOUND_ORDER_WAIT_MS = 60_000;

function providerSeconds(msg: any): number {
  const value = Number(msg?.messageTimestamp ?? NaN);
  return Number.isFinite(value) ? value : Number.MAX_SAFE_INTEGER;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function randomJitter(baseMs: number, jitterRatio: number): number {
  const delta = Math.max(0, Math.floor(baseMs * jitterRatio));
  if (delta === 0) return baseMs;
  const low = baseMs - delta;
  const high = baseMs + delta;
  return low + Math.floor(Math.random() * (high - low + 1));
}

function safeErrorMessage(err: unknown): string {
  if (err instanceof Error) return err.message;
  if (typeof err === 'string') return err;
  return String(err);
}

function forwardUnavailable(message: string): Error & { code: 'ERR_FORWARD_UNAVAILABLE'; retryable: false } {
  const error = new Error(message) as Error & { code: 'ERR_FORWARD_UNAVAILABLE'; retryable: false };
  error.code = 'ERR_FORWARD_UNAVAILABLE';
  error.retryable = false;
  return error;
}

function decodeDownloadedMedia(downloaded: unknown): Buffer | null {
  if (Buffer.isBuffer(downloaded)) return downloaded;
  if (downloaded && typeof downloaded === 'object' && ArrayBuffer.isView(downloaded)) {
    return Buffer.from(downloaded as Uint8Array);
  }
  return null;
}

async function ensureAuthSecurity(authDir: string): Promise<void> {
  await fs.mkdir(authDir, { recursive: true, mode: 0o700 });
  const dirStat = await fs.stat(authDir);
  if ((dirStat.mode & 0o077) !== 0) {
    await fs.chmod(authDir, 0o700);
  }

  const entries = await fs.readdir(authDir).catch(() => [] as string[]);
  for (const name of entries) {
    if (!name.endsWith('.json')) continue;
    const path = `${authDir}/${name}`;
    try {
      const st = await fs.stat(path);
      if (!st.isFile()) continue;
      if ((st.mode & 0o077) !== 0) {
        await fs.chmod(path, 0o600);
      }
    } catch {
      // Ignore stat/chmod races.
    }
  }
}

async function ensureDirPrivate(path: string): Promise<void> {
  await fs.mkdir(path, { recursive: true, mode: 0o700 });
  try {
    const st = await fs.stat(path);
    if ((st.mode & 0o077) !== 0) {
      await fs.chmod(path, 0o700);
    }
  } catch {
    // Ignore chmod failures on unsupported environments.
  }
}

export function mediaExtension(kind: InboundMedia['kind'], mimeType: string | undefined, fileName?: string): string {
  const known = extname(String(fileName || '').trim()).toLowerCase();
  if (known) return known;

  const mime = String(mimeType || '').toLowerCase();
  if (mime.includes('pdf')) return '.pdf';
  if (mime.includes('jpeg') || mime.includes('jpg')) return '.jpg';
  if (mime.includes('png')) return '.png';
  if (mime.includes('webp')) return '.webp';
  if (mime.includes('gif')) return '.gif';
  if (mime.includes('heic')) return '.heic';
  if (mime.includes('bmp')) return '.bmp';
  if (mime.includes('tiff')) return '.tiff';

  if (kind === 'image') return '.jpg';
  if (kind === 'video') return '.mp4';
  if (kind === 'audio') return '.ogg';
  return '.bin';
}

function mediaKindFromMime(mimeType: string | undefined): InboundMedia['kind'] {
  const mime = (mimeType || '').toLowerCase();
  if (mime.startsWith('image/')) return 'image';
  if (mime.startsWith('video/')) return 'video';
  if (mime.startsWith('audio/')) return 'audio';
  return 'document';
}

function limitText(value: string, max = 10_000): string {
  const text = String(value || '');
  if (text.length <= max) return text;
  return text.slice(0, max);
}

function providerMediaBytes(media: any): number | undefined {
  const raw = media?.fileLength ?? media?.fileSize ?? media?.bytes;
  const bytes = typeof raw === 'number' ? raw : Number(raw);
  return Number.isSafeInteger(bytes) && bytes >= 0 ? bytes : undefined;
}

function mediaSha256(buffer: Buffer): string {
  return createHash('sha256').update(buffer).digest('hex');
}

const SHA256_HEX_RE = /^[0-9a-f]{64}$/i;

function normalizeProviderSha256(value: any): string | undefined {
  if (typeof value === 'string') {
    const normalized = value.trim();
    return SHA256_HEX_RE.test(normalized) ? normalized.toLowerCase() : undefined;
  }
  if (Buffer.isBuffer(value) && value.length === 32) return value.toString('hex');
  if (value instanceof Uint8Array && value.length === 32) {
    return Buffer.from(value).toString('hex');
  }
  return undefined;
}

function providerMediaHash(media: any): string | undefined {
  for (const candidate of [media?.sha256, media?.hash, media?.fileSha256]) {
    const normalized = normalizeProviderSha256(candidate);
    if (normalized) return normalized;
  }
  return undefined;
}

function providerMediaMetadata(media: any): Pick<InboundMedia, 'bytes' | 'sha256'> {
  const bytes = providerMediaBytes(media);
  const sha256 = providerMediaHash(media);
  return {
    ...(bytes === undefined ? {} : { bytes }),
    ...(sha256 === undefined ? {} : { sha256 }),
  };
}

function sendResult(
  to: string,
  sent: any,
  clientMessageId?: string,
): {
  to: string;
  messageId?: string;
  providerMessageId?: string;
  clientMessageId?: string;
} {
  const providerMessageId = String(sent?.key?.id || '').trim() || undefined;
  return {
    to,
    messageId: providerMessageId || clientMessageId || undefined,
    providerMessageId,
    clientMessageId: clientMessageId || undefined,
  };
}

function mediaMimeFromFileName(pathOrName: string): string | undefined {
  const ext = extname(pathOrName).toLowerCase();
  if (ext === '.ogg' || ext === '.opus') return 'audio/ogg; codecs=opus';
  if (ext === '.mp3') return 'audio/mpeg';
  if (ext === '.wav') return 'audio/wav';
  if (ext === '.m4a') return 'audio/mp4';
  if (ext === '.jpg' || ext === '.jpeg') return 'image/jpeg';
  if (ext === '.png') return 'image/png';
  if (ext === '.webp') return 'image/webp';
  if (ext === '.gif') return 'image/gif';
  if (ext === '.mp4') return 'video/mp4';
  return undefined;
}

function isWithinRoot(pathToCheck: string, root: string): boolean {
  const rel = relative(root, pathToCheck);
  return rel === '' || (!rel.startsWith('..') && !isAbsolute(rel));
}

async function loadMediaSource(
  input: SendMediaInput,
  options?: { allowedLocalMediaRoots?: string[] },
): Promise<{
  buffer: Buffer;
  mimeType: string;
  fileName?: string;
}> {
  if (input.mediaBase64) {
    const clean = input.mediaBase64.replace(/^data:[^;]+;base64,/, '').trim();
    const buffer = Buffer.from(clean, 'base64');
    if (buffer.length === 0) {
      throw new Error('mediaBase64 decoded to empty payload');
    }
    return {
      buffer,
      mimeType: input.mimeType || 'application/octet-stream',
      fileName: input.fileName,
    };
  }

  if (input.mediaPath) {
    const allowedRoots = (options?.allowedLocalMediaRoots || [])
      .map((value) => String(value || '').trim())
      .filter((value) => value.length > 0)
      .map((value) => resolve(value));
    if (allowedRoots.length === 0) {
      throw {
        code: 'ERR_UNSUPPORTED',
        message: 'mediaPath transport is disabled',
        retryable: false,
      };
    }

    const requestedPath = resolve(input.mediaPath);
    let resolvedPath = requestedPath;
    try {
      resolvedPath = await fs.realpath(requestedPath);
    } catch {
      resolvedPath = requestedPath;
    }
    const allowed = allowedRoots.some((root) => isWithinRoot(resolvedPath, root));
    if (!allowed) {
      throw {
        code: 'ERR_SCHEMA',
        message: 'mediaPath must be under configured outgoing media directory',
        retryable: false,
      };
    }

    const st = await fs.stat(resolvedPath);
    if (!st.isFile()) {
      throw {
        code: 'ERR_SCHEMA',
        message: 'mediaPath must point to a file',
        retryable: false,
      };
    }
    if (st.size <= 0) {
      throw {
        code: 'ERR_SCHEMA',
        message: 'mediaPath file is empty',
        retryable: false,
      };
    }

    const buffer = await fs.readFile(resolvedPath);
    if (buffer.length === 0) {
      throw {
        code: 'ERR_SCHEMA',
        message: 'mediaPath file is empty',
        retryable: false,
      };
    }
    return {
      buffer,
      mimeType: input.mimeType || mediaMimeFromFileName(resolvedPath) || 'application/octet-stream',
      fileName: input.fileName || basename(resolvedPath),
    };
  }

  if (!input.mediaUrl) {
    throw new Error('Missing media source');
  }

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20_000);
  try {
    const res = await fetch(input.mediaUrl, { signal: controller.signal });
    if (!res.ok) {
      throw new Error(`Media download failed with status ${res.status}`);
    }
    const arrayBuffer = await res.arrayBuffer();
    const buffer = Buffer.from(arrayBuffer);
    if (buffer.length === 0) {
      throw new Error('Downloaded media is empty');
    }
    return {
      buffer,
      mimeType: input.mimeType || res.headers.get('content-type') || 'application/octet-stream',
      fileName: input.fileName,
    };
  } finally {
    clearTimeout(timeout);
  }
}


export interface GroupMetadata {
  id: string;
  subject: string;
  subjectOwner?: string;
  subjectTime?: number;
  desc?: string;
  descOwner?: string;
  descTime?: number;
  descId?: string;
  creation?: number;
  owner?: string;
  size?: number;
  participants?: any[];
  isCommunity?: boolean;
  isParentGroup?: boolean;
  isAnnounceGrpRestrict?: boolean;
  isMemberGroup?: boolean;
  restrict?: boolean;
  announce?: boolean;
  ephemeralDuration?: number;
  ephemeralSettingTimestamp?: number;
  inviteCode?: string;
  defaultInviteExpiration?: number;
  inviteLinkPreventJoin?: boolean;
  participantAdInfo?: any;
  groupSet?: {
    addMode?: string;
    editAdmins?: boolean;
    sendMessages?: boolean;
  };
  groupTypes?: any;
  linkedParent?: string;
  groupMetadata?: {
    viewOnce?: boolean;
  };
}

export interface GroupMetadataResult extends GroupMetadata {
  normalizedId: string;
}

export class WhatsAppClient {
  private readonly options: WhatsAppClientOptions;
  private readonly referenceStore: MessageReferenceStore;
  private readonly pollStore: PollReferenceStore;
  private sock: any = null;
  private running = false;
  private loopTask: Promise<void> | null = null;
  private acceptingProviderEvents = false;
  private readonly providerEventHandlers = new Set<Promise<void>>();
  private readonly providerDedupe = new Map<string, { task: Promise<void>; failed: boolean }>();

  private connected = false;
  private reconnectAttempts = 0;
  private lastDisconnectStatus: number | undefined;
  /** Close code of the current connectOnce() cycle only; undefined if it ended without a close. */
  private cycleCloseCode: number | undefined;
  private budget!: ConnectBudget;
  private wakeLoopFn: (() => void) | null = null;
  private healthyTimer: ReturnType<typeof setTimeout> | null = null;
  private readonly inboundChains = new Map<string, Promise<void>>();
  inboundOrderWaitMs = INBOUND_ORDER_WAIT_MS;
  private emittedHoldKey = '';
  private lastError: string | undefined;
  private lastMessageAt: number | undefined;
  private droppedInboundDuplicates = 0;

  private readonly recentInbound = new Map<string, number>();
  private nextInboundCleanupAt = 0;
  private readonly recentOutboundSelf = new Map<string, number>();
  private nextOutboundSelfCleanupAt = 0;
  private readonly quoteCache = new Map<string, { msg: any; expiresAt: number }>();
  private nextQuoteCleanupAt = 0;
  private latestQr: string | null = null;
  private latestQrAt = 0;

  private selfJids = new Set<string>();
  private selfTokens = new Set<string>();

  /** Maps LID user tokens to phone-number JIDs (e.g. "169303366209721" → "491757070305@s.whatsapp.net"). */
  private readonly lidToPhone = new Map<string, string>();
  private readonly lidConflicts = new Set<string>();
  private pendingMembershipCopies: Array<{
    signature: string; source: 'stub' | 'update'; changeId: string; expiresAt: number;
  }> = [];
  private lastSnapshotAtMs = 0;

  private qrWaiters = new Set<(value: string) => void>();
  private connectWaiters = new Set<(value: boolean) => void>();

  constructor(options: WhatsAppClientOptions) {
    this.options = options;
    this.pollStore = new PollReferenceStore(options.pollReferenceFile || defaultPollReferenceFile());
    this.referenceStore = new MessageReferenceStore(
      options.messageReferenceDir || defaultMessageReferenceDir(),
      {
        retentionMs: options.messageReferenceRetentionMs,
        maxEntries: options.messageReferenceMaxEntries,
        maxRecordBytes: options.messageReferenceMaxRecordBytes,
      },
    );
  }

  private get mediaIncomingDir(): string {
    return this.options.mediaIncomingDir || join(process.cwd(), 'media', 'incoming', 'whatsapp');
  }

  private get mediaOutgoingDir(): string {
    return this.options.mediaOutgoingDir || join(process.cwd(), 'media', 'outgoing', 'whatsapp');
  }

  private async ensureMediaDirs(): Promise<void> {
    await ensureDirPrivate(this.mediaIncomingDir);
    await ensureDirPrivate(this.mediaOutgoingDir);
  }

  private async persistInboundImage(msg: any, messageId: string, media: InboundMedia): Promise<InboundMedia> {
    if (!this.sock || media.kind !== 'image') return media;

    const now = new Date();
    const yyyy = String(now.getUTCFullYear());
    const mm = String(now.getUTCMonth() + 1).padStart(2, '0');
    const dd = String(now.getUTCDate()).padStart(2, '0');
    const dayDir = join(this.mediaIncomingDir, yyyy, mm, dd);
    await ensureDirPrivate(dayDir);

    const ext = mediaExtension(media.kind, media.mimeType, media.fileName);
    const filePath = join(dayDir, `${messageId}${ext}`);

    let buffer: Buffer | null = null;
    for (let attempt = 0; attempt <= INBOUND_IMAGE_RETRY_DELAYS_MS.length; attempt += 1) {
      try {
        const downloaded = await downloadMediaMessage(
          msg,
          'buffer',
          {},
          {
            logger: pino({ level: 'silent' }),
            reuploadRequest: this.sock.updateMediaMessage,
          },
        );
        buffer = decodeDownloadedMedia(downloaded);
      } catch {
        if (attempt >= INBOUND_IMAGE_RETRY_DELAYS_MS.length) {
          throw new Error('inbound image download failed after retries');
        }
      }
      if (buffer && buffer.length > 0) break;
      const backoffMs = INBOUND_IMAGE_RETRY_DELAYS_MS[attempt];
      if (backoffMs && backoffMs > 0) {
        await sleep(backoffMs);
      }
    }
    if (!buffer || buffer.length === 0) return media;

    await fs.writeFile(filePath, buffer);
    try {
      await fs.chmod(filePath, 0o600);
    } catch {
      // Ignore chmod failures on unsupported environments.
    }
    return {
      ...media,
      path: filePath,
      bytes: buffer.length,
      sha256: mediaSha256(buffer),
    };
  }

  private async persistInboundAudio(msg: any, messageId: string, media: InboundMedia): Promise<InboundMedia> {
    if (!this.sock || media.kind !== 'audio') return media;
    if (!this.options.persistInboundAudio) return media;

    const now = new Date();
    const yyyy = String(now.getUTCFullYear());
    const mm = String(now.getUTCMonth() + 1).padStart(2, '0');
    const dd = String(now.getUTCDate()).padStart(2, '0');
    const dayDir = join(this.mediaIncomingDir, yyyy, mm, dd);
    await ensureDirPrivate(dayDir);

    const ext = mediaExtension(media.kind, media.mimeType, media.fileName);
    const filePath = join(dayDir, `${messageId}${ext}`);

    const downloaded = await downloadMediaMessage(
      msg,
      'buffer',
      {},
      {
        logger: pino({ level: 'silent' }),
        reuploadRequest: this.sock.updateMediaMessage,
      },
    );

    const downloadedAny: unknown = downloaded;
    let buffer: Buffer | null = null;
    if (Buffer.isBuffer(downloadedAny)) {
      buffer = downloadedAny;
    } else if (downloadedAny && typeof downloadedAny === 'object' && ArrayBuffer.isView(downloadedAny)) {
      buffer = Buffer.from(downloadedAny as Uint8Array);
    }
    if (!buffer || buffer.length === 0) return media;

    await fs.writeFile(filePath, buffer);
    try {
      await fs.chmod(filePath, 0o600);
    } catch {
      // Ignore chmod failures on unsupported environments.
    }
    return {
      ...media,
      path: filePath,
      bytes: buffer.length,
      sha256: mediaSha256(buffer),
    };
  }

  private async persistInboundVideo(msg: any, messageId: string, media: InboundMedia): Promise<InboundMedia> {
    if (!this.sock || media.kind !== 'video') return media;
    if (this.options.persistInboundVideo === false) return media;

    const now = new Date();
    const yyyy = String(now.getUTCFullYear());
    const mm = String(now.getUTCMonth() + 1).padStart(2, '0');
    const dd = String(now.getUTCDate()).padStart(2, '0');
    const dayDir = join(this.mediaIncomingDir, yyyy, mm, dd);
    await ensureDirPrivate(dayDir);

    const ext = mediaExtension(media.kind, media.mimeType, media.fileName);
    const filePath = join(dayDir, `${messageId}${ext}`);

    const downloaded = await downloadMediaMessage(
      msg,
      'buffer',
      {},
      {
        logger: pino({ level: 'silent' }),
        reuploadRequest: this.sock.updateMediaMessage,
      },
    );

    const downloadedAny: unknown = downloaded;
    let buffer: Buffer | null = null;
    if (Buffer.isBuffer(downloadedAny)) {
      buffer = downloadedAny;
    } else if (downloadedAny && typeof downloadedAny === 'object' && ArrayBuffer.isView(downloadedAny)) {
      buffer = Buffer.from(downloadedAny as Uint8Array);
    }
    if (!buffer || buffer.length === 0) return media;

    await fs.writeFile(filePath, buffer);
    try {
      await fs.chmod(filePath, 0o600);
    } catch {
      // Ignore chmod failures on unsupported environments.
    }
    return {
      ...media,
      path: filePath,
      bytes: buffer.length,
      sha256: mediaSha256(buffer),
    };
  }

  private async persistInboundSticker(msg: any, messageId: string, media: InboundMedia): Promise<InboundMedia> {
    if (!this.sock || media.kind !== 'sticker') return media;
    if (this.options.persistInboundSticker === false) return media;

    const now = new Date();
    const yyyy = String(now.getUTCFullYear());
    const mm = String(now.getUTCMonth() + 1).padStart(2, '0');
    const dd = String(now.getUTCDate()).padStart(2, '0');
    const dayDir = join(this.mediaIncomingDir, yyyy, mm, dd);
    await ensureDirPrivate(dayDir);

    const ext = mediaExtension(media.kind, media.mimeType, media.fileName);
    const filePath = join(dayDir, `${messageId}${ext}`);

    const downloaded = await downloadMediaMessage(
      msg,
      'buffer',
      {},
      {
        logger: pino({ level: 'silent' }),
        reuploadRequest: this.sock.updateMediaMessage,
      },
    );

    const downloadedAny: unknown = downloaded;
    let buffer: Buffer | null = null;
    if (Buffer.isBuffer(downloadedAny)) {
      buffer = downloadedAny;
    } else if (downloadedAny && typeof downloadedAny === 'object' && ArrayBuffer.isView(downloadedAny)) {
      buffer = Buffer.from(downloadedAny as Uint8Array);
    }
    if (!buffer || buffer.length === 0) return media;

    await fs.writeFile(filePath, buffer);
    try {
      await fs.chmod(filePath, 0o600);
    } catch {
      // Ignore chmod failures on unsupported environments.
    }
    return {
      ...media,
      path: filePath,
      bytes: buffer.length,
      sha256: mediaSha256(buffer),
    };
  }

  private async persistInboundDocument(msg: any, messageId: string, media: InboundMedia): Promise<InboundMedia> {
    if (!this.sock || media.kind !== 'document') return media;
    if (this.options.persistInboundDocument === false) return media;

    const now = new Date();
    const yyyy = String(now.getUTCFullYear());
    const mm = String(now.getUTCMonth() + 1).padStart(2, '0');
    const dd = String(now.getUTCDate()).padStart(2, '0');
    const dayDir = join(this.mediaIncomingDir, yyyy, mm, dd);
    await ensureDirPrivate(dayDir);

    const ext = mediaExtension(media.kind, media.mimeType, media.fileName);
    const filePath = join(dayDir, `${messageId}${ext}`);

    const downloaded = await downloadMediaMessage(
      msg,
      'buffer',
      {},
      {
        logger: pino({ level: 'silent' }),
        reuploadRequest: this.sock.updateMediaMessage,
      },
    );

    const buffer = decodeDownloadedMedia(downloaded);
    if (!buffer || buffer.length === 0) return media;

    await fs.writeFile(filePath, buffer);
    try {
      await fs.chmod(filePath, 0o600);
    } catch {
      // Ignore chmod failures on unsupported environments.
    }
    return {
      ...media,
      path: filePath,
      bytes: buffer.length,
      sha256: mediaSha256(buffer),
    };
  }

  async start(): Promise<void> {
    if (this.running) return;
    await this.referenceStore.open();
    await this.pollStore.open();
    await this.ensureMediaDirs();
    this.budget ??= new ConnectBudget(this.options.connectBudgetFile || defaultConnectBudgetFile());
    this.clearHoldIfRelinked();
    this.acceptingProviderEvents = true;
    this.running = true;
    this.loopTask = this.runLoop();
  }

  private admitProviderEvent(handler: () => void | Promise<void>): Promise<void> | undefined {
    if (!this.acceptingProviderEvents) return undefined;
    let tracked: Promise<void>;
    tracked = Promise.resolve()
      .then(handler)
      .catch((error: unknown) => {
        this.lastError = safeErrorMessage(error);
        this.options.onError(`provider_event_failed: ${this.lastError}`);
      })
      .finally(() => this.providerEventHandlers.delete(tracked));
    this.providerEventHandlers.add(tracked);
    return tracked;
  }

  private async drainProviderEvents(): Promise<void> {
    while (this.providerEventHandlers.size > 0) {
      await Promise.allSettled(Array.from(this.providerEventHandlers));
    }
  }

  private admitDedupeEvent(
    key: string,
    handler: () => void | Promise<void>,
    onDuplicate?: () => void,
  ): Promise<void> | undefined {
    if (!this.acceptingProviderEvents) return undefined;
    const previous = this.providerDedupe.get(key);
    const entry = { task: Promise.resolve(), failed: false };
    const task = this.admitProviderEvent(async () => {
      if (previous) {
        await previous.task;
        if (!this.acceptingProviderEvents) return;
      }
      if (this.hasSeenInbound(key)) {
        onDuplicate?.();
        return;
      }
      try {
        await handler();
        this.markSeenInbound(key);
      } catch (error) {
        entry.failed = true;
        this.recentInbound.delete(key);
        throw error;
      }
    });
    if (!task) return undefined;
    entry.task = task;
    this.providerDedupe.set(key, entry);
    const clearEntry = () => {
      if (this.providerDedupe.get(key) === entry) this.providerDedupe.delete(key);
    };
    void task.then(clearEntry, clearEntry);
    return task;
  }

  stopIntake(): void {
    this.acceptingProviderEvents = false;
    this.running = false;
    this.clearHealthyTimer();
    this.wakeLoop();
    this.connected = false;
    this.resolveConnected(false);
    if (this.sock) {
      try {
        this.sock.end(undefined);
      } catch {
        // Ignore end failures.
      }
    }
  }

  private async runLoop(): Promise<void> {
    const maxDelayMs = 15 * 60_000;
    const initialDelayMs = 2_000;
    let immediate = false;
    while (this.running) {
      let probe = false;
      if (!immediate) {
        const decision = this.budget.decide();
        if (decision.action === 'hold') {
          this.emitHoldOnce(decision.hold.kind, {
            statusCode: decision.hold.code,
            reason: decision.hold.reason,
            since: decision.hold.since,
          });
          // Zero attempts until the owner relinks (loginStart) or resumes (resetBudget).
          await this.sleepInterruptible(6 * 3_600_000);
          continue;
        }
        if (decision.action === 'wait') {
          this.emitHoldOnce(decision.why, {
            waitMs: decision.ms,
            nextAttemptAt: Date.now() + decision.ms,
            lastDisconnectStatus: this.lastDisconnectStatus,
          });
          await this.sleepInterruptible(decision.ms);
          continue;
        }
        probe = decision.probe;
        this.budget.recordAttempt(probe);
      }
      const wasImmediate = immediate;
      immediate = false;
      this.cycleCloseCode = undefined;
      try {
        await this.connectOnce();
      } catch (err) {
        this.lastError = safeErrorMessage(err);
        this.options.onError(this.lastError);
      }

      if (!this.running) break;

      const { reason, cls } = classifyWhatsAppDisconnect(this.cycleCloseCode);
      if (this.cycleCloseCode === 440 && this.budget.recordReplaced()) {
        this.budget.holdNeedsHuman(440, 'connection_replaced_twice');
        continue;
      }
      if (cls === 'needs_human') {
        this.budget.holdNeedsHuman(this.cycleCloseCode, reason);
        continue;
      }
      if (cls === 'needs_restart' && !wasImmediate) {
        immediate = true;
        continue;
      }

      this.reconnectAttempts += 1;
      this.options.onStatus('reconnecting', {
        reconnectAttempts: this.reconnectAttempts,
        lastDisconnectStatus: this.lastDisconnectStatus,
        probe,
      });

      const backoff = Math.min(maxDelayMs, initialDelayMs * 2 ** Math.max(0, this.reconnectAttempts - 1));
      await this.sleepInterruptible(randomJitter(backoff, 0.25));
    }
  }

  private emitHoldOnce(status: string, detail: Record<string, unknown>): void {
    const key = `${status}:${String(detail.since ?? detail.nextAttemptAt ?? '')}`;
    if (key === this.emittedHoldKey) return;
    this.emittedHoldKey = key;
    this.options.onStatus(status, detail);
  }

  private sleepInterruptible(ms: number): Promise<void> {
    return new Promise((resolve) => {
      const timer = setTimeout(done, ms);
      const self = this;
      function done(): void {
        clearTimeout(timer);
        if (self.wakeLoopFn === done) self.wakeLoopFn = null;
        resolve();
      }
      this.wakeLoopFn = done;
    });
  }

  private wakeLoop(): void {
    this.wakeLoopFn?.();
  }

  /** Owner action (relink or resume): forget the hold and spent attempts, try now. */
  resetBudget(): void {
    this.budget?.reset();
    this.emittedHoldKey = '';
    this.reconnectAttempts = 0;
    this.wakeLoop();
  }

  /** A needs_human hold ends by itself once the auth folder holds new or no credentials. */
  private clearHoldIfRelinked(): void {
    const hold = this.budget.hold;
    if (hold?.kind !== 'needs_human') return;
    try {
      const credsMtime = statSync(join(this.options.authDir, 'creds.json')).mtimeMs;
      if (credsMtime > hold.since) this.budget.reset();
    } catch {
      this.budget.reset(); // no creds.json: a fresh relink, QR codes are not login attempts
    }
  }

  private clearHealthyTimer(): void {
    if (this.healthyTimer) clearTimeout(this.healthyTimer);
    this.healthyTimer = null;
  }

  private scheduleHealthyReset(): void {
    this.clearHealthyTimer();
    this.healthyTimer = setTimeout(() => {
      this.healthyTimer = null;
      if (this.connected) {
        this.budget.reset();
        this.emittedHoldKey = '';
      }
    }, this.budget.healthyAfterMs);
    this.healthyTimer.unref?.();
  }

  /**
   * Translate an array of mention JIDs, replacing LID JIDs with phone JIDs
   * where a mapping is known. Returns translated JIDs and a token replacement
   * map (LID token → phone token) for rewriting mention text.
   */
  private translateMentions(mentions: string[] | undefined, historyMentionsResolved = false): {
    jids: string[] | undefined;
    textReplacements: Map<string, string>;
  } {
    const textReplacements = new Map<string, string>();
    if (historyMentionsResolved) {
      if (!validHistoryMentions({ historyMentionsResolved, mentions })) throw new Error('Unresolved history mention');
      return { jids: mentions, textReplacements };
    }
    if (!mentions || mentions.length === 0) return { jids: mentions, textReplacements };
    const result: string[] = [];
    const seen = new Set<string>();
    for (const jid of mentions) {
      const phone = jid.endsWith('@lid') ? this.resolvePhoneJid(jid) : undefined;
      const resolved = phone || jid;
      if (phone) {
        const lidToken = jidUserToken(jid);
        const phoneToken = jidUserToken(phone);
        if (lidToken && phoneToken) {
          textReplacements.set(lidToken, phoneToken);
        }
      }
      if (!seen.has(resolved)) {
        seen.add(resolved);
        result.push(resolved);
      }
    }
    return { jids: result.length > 0 ? result : undefined, textReplacements };
  }

  /**
   * Resolve a JID through the LID→phone cache.
   * Returns the phone JID if the input is a LID, otherwise returns undefined.
   */
  resolvePhoneJid(jid: string): string | undefined {
    const normalized = normalizeJid(jid);
    if (!normalized) return undefined;
    // Already a phone JID — no translation needed.
    if (normalized.endsWith('@s.whatsapp.net')) return undefined;
    const token = jidUserToken(normalized);
    if (!token) return undefined;
    if (this.lidConflicts.has(token)) return undefined;
    return this.lidToPhone.get(token);
  }

  private phoneJidForParticipant(jid: string): string | undefined {
    const normalized = normalizeJid(jid);
    if (normalized.endsWith('@s.whatsapp.net')) return normalized;
    return this.resolvePhoneJid(normalized);
  }

  isLidConflict(jid: string): boolean {
    const token = jidUserToken(normalizeJid(jid));
    return Boolean(token && this.lidConflicts.has(token));
  }

  /**
   * Populate the LID→phone cache from group metadata participants.
   * Each participant may carry both `id` (phone JID) and `lid` (LID JID).
   */
  private groupMetadataFetchSequence = 0;
  private groupMetadataFetch?: {
    operation: number; fetching: boolean;
    observations: Map<string, { at: number; emitted: boolean; fetched: boolean }>;
  };

  private groupMetadataSnapshotTime(update: any, side: 'emitted' | 'fetched'): number {
    const fetch = this.groupMetadataFetch;
    const digest = createHash('sha256').update(JSON.stringify([
      normalizeJid(update?.id ?? ''), update?.subject, update?.desc,
    ])).digest('hex');
    const key = `${fetch?.operation ?? 0}:${digest}`;
    const linked = fetch && (fetch.fetching || side === 'fetched' || fetch.observations.has(key));
    let observation = linked ? fetch.observations.get(key) : undefined;
    if (!observation) {
      const at = Math.max(nowMs(), this.lastSnapshotAtMs + 1);
      this.lastSnapshotAtMs = at;
      observation = { at, emitted: false, fetched: false };
      if (linked) {
        // Only this fetch's metadata is retained; the next operation replaces the map.
        fetch.observations.set(key, observation);
      }
    }
    observation[side] = true;
    if (linked && observation.emitted && observation.fetched) fetch.observations.delete(key);
    return observation.at;
  }

  private async refreshLidCache(): Promise<void> {
    if (!this.sock || !this.connected) return;
    try {
      this.groupMetadataFetch = {
        operation: ++this.groupMetadataFetchSequence, fetching: true, observations: new Map(),
      };
      const all = await this.sock.groupFetchAllParticipating();
      this.groupMetadataFetch.fetching = false;
      let added = 0;
      for (const meta of Object.values(all || {})) {
        const participants = (meta as any)?.participants;
        if (!Array.isArray(participants)) continue;
        for (const p of participants) {
          // Baileys 7.x: participant.id is the LID, participant.phoneNumber is the phone JID.
          const phoneRaw = typeof p?.phoneNumber === 'string' ? p.phoneNumber : '';
          const lidRaw = typeof p?.id === 'string' ? p.id : '';
          const phoneJid = normalizeJid(phoneRaw);
          const lidToken = jidUserToken(lidRaw);
          if (phoneJid && phoneJid.endsWith('@s.whatsapp.net') && lidToken) {
            const existing = this.lidToPhone.get(lidToken);
            if (existing && existing !== phoneJid) {
              this.lidConflicts.add(lidToken);
              this.options.onStatus('lid_mapping_conflict', { lid: lidToken });
              continue;
            }
            if (this.lidConflicts.has(lidToken)) continue;
            if (!existing) added++;
            this.lidToPhone.set(lidToken, phoneJid);
          }
        }
      }
      const snapshotAtMs = Math.max(nowMs(), this.lastSnapshotAtMs + 1);
      this.lastSnapshotAtMs = snapshotAtMs;
      for (const [chatRaw, meta] of Object.entries(all || {})) {
        const chatJid = normalizeJid(chatRaw);
        if (!chatJid.endsWith('@g.us') || chatJid.length > 128) continue;
        const native = (meta as any)?.participants;
        const roster = Array.isArray(native) ? native.map((participant: any) => ({
          ...membershipParticipant(participant),
          admin: participant?.admin === 'admin' || participant?.admin === 'superadmin',
        })) : [];
        const complete = Array.isArray(native) && roster.every((participant) => participant.lid || participant.phoneJid);
        const payload: Record<string, unknown> = {
          chatJid, snapshotAtMs, participants: complete ? roster : [],
          complete, memberCount: Array.isArray(native) ? native.length : 0,
        };
        const identity = deriveProviderEventIdentity('membership_snapshot', this.options.accountId ?? 'default', payload);
        const envelope = createEventEnvelope({
          type: 'membership_snapshot', accountId: this.options.accountId,
          payload, observedAt: nowMs(), ...identity,
        });
        if (Buffer.byteLength(JSON.stringify(envelope), 'utf8') > MAX_BRIDGE_FRAME_BYTES) {
          payload.complete = false;
          payload.participants = [];
        }
        await this.options.onSignal?.('membership_snapshot', payload);
        const observation = { ...(meta as object), id: chatJid };
        await this.handleGroupUpdate(observation, true, this.groupMetadataSnapshotTime(observation, 'fetched'));
      }
      this.options.onStatus('lid_cache_refreshed', { size: this.lidToPhone.size, added });
    } catch (err) {
      this.lastError = safeErrorMessage(err);
      this.options.onError(`lid_cache_refresh_failed: ${this.lastError}`);
    }
  }

  private async handleGroupUpdate(update: any, snapshot = false, observedAtMs = nowMs()): Promise<void> {
    const chatJid = normalizeJid(typeof update?.id === 'string' ? update.id : '');
    if (!chatJid.endsWith('@g.us') || chatJid.length > 128) return;
    for (const [field, kind, owner, time] of [
      ['subject', 'group_subject', 'subjectOwner', 'subjectTime'],
      ['desc', 'group_description', 'descOwner', 'descTime'],
    ] as const) {
      if (typeof update[field] !== 'string') continue;
      const payload: Record<string, unknown> = { chatJid, value: update[field], observedAtMs, snapshot };
      if (!snapshot) {
        // Notification author is the actor; metadata owner is only a fallback.
        const actorRaw = [update.author, update.authorPn, update[owner]].find(
          value => typeof value === 'string' && value.trim());
        const actorJid = normalizeJid(actorRaw ?? '');
        if (actorJid) payload.actorJid = actorJid;
        const seconds = update[time];
        if (typeof seconds === 'number' && Number.isSafeInteger(seconds * 1000) && seconds >= 0) {
          payload.occurredMs = seconds * 1000;
        }
      }
      const identity = deriveProviderEventIdentity(kind, this.options.accountId ?? 'default', payload);
      if (!identity) throw new Error('Invalid group metadata payload');
      await this.emitSignal(kind, identity.eventKey, payload);
    }
  }

  private captureMembershipChange(
    source: 'stub' | 'update',
    payload: Record<string, unknown>,
    sourceCopyId: string,
  ): Promise<void> | undefined {
    if (!this.options.onSignal) return undefined;
    const dedupeKey = createHash('sha1')
      .update(`membership:${payload.chatJid}:${sourceCopyId}`).digest('hex');
    return this.admitDedupeEvent(dedupeKey, async () => {
      const timestamp = nowMs();
      this.pendingMembershipCopies = this.pendingMembershipCopies.filter((copy) => copy.expiresAt > timestamp);
      const withKnownPhone = (participant: MembershipParticipant): MembershipParticipant => {
        const phoneJid = participant.phoneJid || (participant.lid ? this.resolvePhoneJid(participant.lid) : undefined);
        return phoneJid ? { ...participant, phoneJid } : participant;
      };
      const participants = (payload.participants as MembershipParticipant[]).map(withKnownPhone);
      // Both native copies may expose different phone metadata; prefer their shared LID.
      const signature = JSON.stringify([
        payload.chatJid, payload.action,
        participants.map((participant) => participant.lid || participant.phoneJid).sort(),
      ]);
      const counterpart = this.pendingMembershipCopies.findIndex((copy) =>
        copy.source !== source && copy.signature === signature,
      );
      const changeId = counterpart >= 0
        ? this.pendingMembershipCopies.splice(counterpart, 1)[0].changeId
        : source === 'stub' && payload.messageId ? `stub:${payload.messageId}` : `${source}:${randomUUID()}`;
      if (counterpart < 0) {
        this.pendingMembershipCopies.push({ signature, source, changeId,
          expiresAt: timestamp + MEMBERSHIP_CORRELATION_TTL_MS });
        if (this.pendingMembershipCopies.length > MEMBERSHIP_CORRELATION_MAX) this.pendingMembershipCopies.shift();
      }
      await this.options.onSignal?.('membership_change', {
        ...payload, participants,
        ...(payload.actor ? { actor: withKnownPhone(payload.actor as MembershipParticipant) } : {}),
        changeId, sourceCopyId,
      });
    });
  }

  private handleParticipantUpdate(update: any): Promise<void> | undefined {
    const chatJid = normalizeJid(typeof update?.id === 'string' ? update.id : '');
    const participants = membershipParticipants(update?.participants);
    const action = update?.action;
    if (!chatJid.endsWith('@g.us') || chatJid.length > 128 || !participants ||
        !['add', 'remove', 'promote', 'demote', 'modify'].includes(action)) return undefined;
    const actor = membershipParticipant(update.author, update.authorPn);
    return this.captureMembershipChange('update', {
      chatJid, action, participants,
      ...(actor.lid || actor.phoneJid ? { actor } : {}),
      // This pinned provider event has neither a native timestamp nor a message ID.
      providerTimestampMs: null,
    }, `update:${randomUUID()}`);
  }

  private updateSelfIds(state: any): void {
    this.selfJids.clear();
    this.selfTokens.clear();
    const me = state?.creds?.me;
    for (const key of ['id', 'lid']) {
      const raw = typeof me?.[key] === 'string' ? me[key].trim() : '';
      if (!raw) continue;
      const normalized = normalizeJid(raw);
      if (normalized) this.selfJids.add(normalized);
      const token = jidUserToken(raw);
      if (token) this.selfTokens.add(token);
    }
  }

  private cleanupRecentInbound(): void {
    const now = nowMs();
    if (now < this.nextInboundCleanupAt && this.recentInbound.size <= INBOUND_DEDUPE_MAX) return;
    this.nextInboundCleanupAt = now + INBOUND_DEDUPE_CLEANUP_INTERVAL_MS;
    for (const [key, expiresAt] of this.recentInbound.entries()) {
      if (expiresAt <= now) this.recentInbound.delete(key);
    }
    if (this.recentInbound.size <= INBOUND_DEDUPE_MAX) return;
    const entries = Array.from(this.recentInbound.entries()).sort((a, b) => a[1] - b[1]);
    const overflow = this.recentInbound.size - INBOUND_DEDUPE_MAX;
    for (let i = 0; i < overflow; i += 1) {
      this.recentInbound.delete(entries[i][0]);
    }
  }

  private hasSeenInbound(key: string): boolean {
    this.cleanupRecentInbound();
    const now = nowMs();
    const existing = this.recentInbound.get(key);
    if (existing && existing > now) return true;
    return false;
  }

  private markSeenInbound(key: string): void {
    this.cleanupRecentInbound();
    this.recentInbound.set(key, nowMs() + INBOUND_DEDUPE_TTL_MS);
  }

  private extractEditPayload(update: any): Record<string, unknown> | null {
    const chatJid = normalizeJid(String(update?.key?.remoteJid || ''));
    const messageId = String(update?.key?.id || '').trim();
    if (!chatJid || !messageId) return null;

    const payload: Record<string, unknown> = { chatJid, messageId };
    const participantJid = normalizeJid(String(update?.key?.participant || ''));
    if (participantJid) payload.participantJid = participantJid;

    const timestamp = Number(update?.update?.messageTimestamp ?? update?.messageTimestamp ?? 0);
    if (Number.isFinite(timestamp) && timestamp > 0) payload.timestamp = timestamp;

    const edited = update?.update?.message?.editedMessage?.message;
    if (edited) {
      const replacement = this.extractMessageTextAndMedia({ message: edited });
      if (replacement.text !== null) payload.text = replacement.text;
      if (replacement.media) payload.media = replacement.media;
    }

    const revisionRaw =
      edited?.revision ??
      edited?.editVersion ??
      update?.update?.revision ??
      update?.revision;
    const revision = Number(revisionRaw);
    if (Number.isSafeInteger(revision) && revision >= 0) payload.revision = revision;
    return payload;
  }

  private cleanupRecentOutboundSelf(): void {
    const now = nowMs();
    if (now < this.nextOutboundSelfCleanupAt && this.recentOutboundSelf.size <= OUTBOUND_SELF_FILTER_MAX) return;
    this.nextOutboundSelfCleanupAt = now + OUTBOUND_SELF_FILTER_CLEANUP_INTERVAL_MS;
    for (const [key, expiresAt] of this.recentOutboundSelf.entries()) {
      if (expiresAt <= now) this.recentOutboundSelf.delete(key);
    }
    if (this.recentOutboundSelf.size <= OUTBOUND_SELF_FILTER_MAX) return;
    const entries = Array.from(this.recentOutboundSelf.entries()).sort((a, b) => a[1] - b[1]);
    const overflow = this.recentOutboundSelf.size - OUTBOUND_SELF_FILTER_MAX;
    for (let i = 0; i < overflow; i += 1) {
      this.recentOutboundSelf.delete(entries[i][0]);
    }
  }

  /**
   * Emit one journal signal. The same dedupe discipline as inbound messages: a repeated
   * provider event is dropped instead of journaled twice.
   */
  private emitSignal(
    kind: 'edit' | 'delete' | 'reaction' | 'receipt' | 'group_subject' | 'group_description',
    identity: string,
    payload: Record<string, unknown>,
  ): Promise<void> | undefined {
    const emit = this.options.onSignal;
    if (!emit) return undefined;
    const dedupeKey = createHash('sha1').update(`signal:${kind}:${identity}`).digest('hex');
    return this.admitDedupeEvent(dedupeKey, async () => {
      try {
        await emit(kind, payload);
      } catch (err) {
        this.recentInbound.delete(dedupeKey);
        this.lastError = err instanceof Error ? err.message : String(err);
        this.options.onError(`signal_emit_failed: ${this.lastError}`);
        throw err;
      }
    });
  }

  /** Answer a lookup from the exact local reference and outbound-self stores. */
  async lookupMessage(input: { chatJid: string; messageId: string }): Promise<{
    status: 'found' | 'absent' | 'unsupported';
    messageId?: string;
  }> {
    const chatJid = normalizeJid(input.chatJid);
    const messageId = String(input.messageId || '').trim();
    if (!chatJid || !messageId) return { status: 'unsupported' };
    this.cleanupQuoteCache();
    if (this.quoteCache.has(`${chatJid}:${messageId}`)) {
      return { status: 'found', messageId };
    }
    const outboundKey = this.outboundSelfKey(chatJid, messageId);
    if (outboundKey && this.recentOutboundSelf.has(outboundKey)) {
      return { status: 'found', messageId };
    }
    try {
      return (await this.referenceStore.has(chatJid, messageId))
        ? { status: 'found', messageId }
        : { status: 'absent' };
    } catch (error) {
      this.reportReferenceFailure(error);
      return { status: 'unsupported' };
    }
  }

  private outboundSelfKey(chatJidRaw: string, messageIdRaw: string): string | null {
    const chatJid = normalizeJid(chatJidRaw);
    const messageId = String(messageIdRaw || '').trim();
    if (!chatJid || !messageId) return null;
    return `${chatJid}:${messageId}`;
  }

  private rememberOutboundSelfMessage(chatJidRaw: string, sendResult: any): void {
    const messageId = String(sendResult?.key?.id || '').trim();
    if (!messageId) return;
    const key = this.outboundSelfKey(chatJidRaw, messageId);
    if (!key) return;
    this.cleanupRecentOutboundSelf();
    this.recentOutboundSelf.set(key, nowMs() + OUTBOUND_SELF_FILTER_TTL_MS);
  }

  private wasOutboundSelfMessage(chatJidRaw: string, messageIdRaw: string): boolean {
    const key = this.outboundSelfKey(chatJidRaw, messageIdRaw);
    if (!key) return false;
    this.cleanupRecentOutboundSelf();
    const now = nowMs();
    const expiresAt = this.recentOutboundSelf.get(key);
    if (!expiresAt || expiresAt <= now) {
      if (expiresAt) this.recentOutboundSelf.delete(key);
      return false;
    }
    return true;
  }

  private cleanupQuoteCache(): void {
    const now = nowMs();
    if (now < this.nextQuoteCleanupAt && this.quoteCache.size <= INBOUND_QUOTE_MAX) return;
    this.nextQuoteCleanupAt = now + INBOUND_QUOTE_CLEANUP_INTERVAL_MS;
    for (const [key, entry] of this.quoteCache.entries()) {
      if (entry.expiresAt <= now) this.quoteCache.delete(key);
    }
    while (this.quoteCache.size > INBOUND_QUOTE_MAX) {
      const oldest = this.quoteCache.keys().next().value as string | undefined;
      if (!oldest) break;
      this.quoteCache.delete(oldest);
    }
  }

  private quoteKey(chatJid: string, messageId: string): string {
    return `${chatJid}:${messageId}`;
  }

  private storeInboundForQuote(chatJid: string, messageId: string, msg: any): void {
    if (!chatJid || !messageId || !msg) return;
    this.cleanupQuoteCache();
    const now = nowMs();
    this.quoteCache.set(this.quoteKey(chatJid, messageId), { msg, expiresAt: now + INBOUND_QUOTE_TTL_MS });
    while (this.quoteCache.size > INBOUND_QUOTE_MAX) {
      const oldest = this.quoteCache.keys().next().value as string | undefined;
      if (!oldest) break;
      this.quoteCache.delete(oldest);
    }
  }

  private async resolveQuotedMessage(chatJidRaw: string, replyToMessageId: string | undefined): Promise<any | undefined> {
    const chatJid = normalizeJid(chatJidRaw);
    const messageId = String(replyToMessageId || '').trim();
    if (!chatJid || !messageId) return undefined;
    this.cleanupQuoteCache();
    const now = nowMs();
    const key = this.quoteKey(chatJid, messageId);
    const entry = this.quoteCache.get(key);
    if (entry && entry.expiresAt <= now) {
      this.quoteCache.delete(key);
    } else if (entry) {
      return entry.msg;
    }
    return this.referenceStore.get(chatJid, messageId).catch((error: unknown) => {
      this.reportReferenceFailure(error);
      return undefined;
    });
  }

  private reportReferenceFailure(error: unknown): void {
    this.lastError = safeErrorMessage(error);
    this.options.onError(`message_reference_store_failed: ${this.lastError}`);
  }

  private async persistMessageReference(chatJid: string, messageId: string, message: unknown): Promise<void> {
    try {
      if (await this.referenceStore.put(chatJid, messageId, message)) return;
      this.options.onError('message_reference_store_rejected');
    } catch (error) {
      this.reportReferenceFailure(error);
    }
  }

  private sameKnownParticipant(leftRaw: string, rightRaw: string): boolean {
    const left = normalizeJid(leftRaw);
    const right = normalizeJid(rightRaw);
    if (!left || !right) return false;
    if (left === right) return true;
    const phoneJid = (jid: string) =>
      jid.endsWith('@s.whatsapp.net') ? jid : this.resolvePhoneJid(jid);
    const leftPhone = phoneJid(left);
    const rightPhone = phoneJid(right);
    return Boolean(leftPhone && rightPhone && leftPhone === rightPhone);
  }

  /** Shared by encrypted-edit lookup and Baileys retry/resend requests; scope every return. */
  private async getMessage(key: any): Promise<any | undefined> {
    const chatJid = normalizeJid(String(key?.remoteJid || ''));
    const messageId = String(key?.id || '').trim();
    if (!chatJid || !messageId || typeof key?.fromMe !== 'boolean') return undefined;

    this.cleanupQuoteCache();
    const cacheKey = this.quoteKey(chatJid, messageId);
    const cacheEntry = this.quoteCache.get(cacheKey);
    let message: any;
    if (cacheEntry && cacheEntry.expiresAt > nowMs()) {
      message = cacheEntry.msg;
    } else if (cacheEntry) {
      this.quoteCache.delete(cacheKey);
    }
    if (!message) {
      try {
        message = await this.referenceStore.get(chatJid, messageId);
      } catch (error) {
        this.reportReferenceFailure(error);
        return undefined;
      }
    }
    const storedKey = message?.key;
    if (
      !storedKey ||
      normalizeJid(String(storedKey.remoteJid || '')) !== chatJid ||
      String(storedKey.id || '').trim() !== messageId ||
      typeof storedKey.fromMe !== 'boolean' ||
      storedKey.fromMe !== key.fromMe
    ) {
      return undefined;
    }

    if (chatJid.endsWith('@g.us')) {
      const requestedParticipant = normalizeJid(String(key?.participant || ''));
      const storedParticipant = normalizeJid(String(storedKey.participant || ''));
      if (!this.sameKnownParticipant(requestedParticipant, storedParticipant)) return undefined;
    }

    return message.message && typeof message.message === 'object' ? message.message : undefined;
  }

  private encryptedEditObservation(msg: any): {
    targetMessageId?: string;
    encryptedEdit: Record<string, unknown>;
  } | undefined {
    const encrypted = msg?.message?.secretEncryptedMessage;
    // SecretEncType.MESSAGE_EDIT's wire value is 2; no Baileys-private enum is imported.
    if (!encrypted || typeof encrypted !== 'object' || encrypted.secretEncType !== 2) return undefined;

    const encryptedEdit: Record<string, unknown> = { kind: 'secretEncryptedMessage' };
    for (const field of ['encPayload', 'encIv']) {
      const value = encrypted[field];
      if (value instanceof Uint8Array) encryptedEdit[field] = Buffer.from(value).toString('base64');
    }
    if (typeof encrypted.secretEncType === 'number' && Number.isFinite(encrypted.secretEncType)) {
      encryptedEdit.secretEncType = encrypted.secretEncType;
    }

    const target = encrypted.targetMessageKey;
    if (!target || typeof target !== 'object') return { encryptedEdit };
    const targetMessageId = String(target.id || '').trim();
    const targetKey: Record<string, unknown> = {};
    const remoteJid = normalizeJid(String(target.remoteJid || ''));
    const participant = normalizeJid(String(target.participant || ''));
    if (remoteJid) targetKey.remoteJid = remoteJid;
    if (targetMessageId) targetKey.id = targetMessageId;
    if (typeof target.fromMe === 'boolean') targetKey.fromMe = target.fromMe;
    if (participant) targetKey.participant = participant;
    if (Object.keys(targetKey).length) encryptedEdit.targetMessageKey = targetKey;
    return { targetMessageId: targetMessageId || undefined, encryptedEdit };
  }

  private async processEncryptedMessageObservation(
    msg: any,
    chatJid: string,
    messageId: string,
    observation: { targetMessageId?: string; encryptedEdit: Record<string, unknown> },
  ): Promise<void> {
    const isGroup = chatJid.endsWith('@g.us');
    const participantJid = resolveParticipantJid(msg, String(msg?.key?.remoteJid || ''), isGroup);
    const timestampRaw = msg?.messageTimestamp;
    const timestamp = typeof timestampRaw === 'number' ? timestampRaw : Number(timestampRaw || 0);
    this.lastMessageAt = nowMs();
    await this.options.onMessage({
      messageId,
      chatJid,
      participantJid,
      senderId: jidUserToken(participantJid || chatJid),
      senderPhoneJid: this.phoneJidForParticipant(participantJid),
      lidConflict: this.isLidConflict(participantJid),
      senderName: (msg?.pushName || '').trim() || undefined,
      isGroup,
      text: '',
      timestamp: Number.isFinite(timestamp) ? timestamp : Math.floor(nowMs() / 1000),
      mentionedJids: [],
      mentionedBot: false,
      replyToBot: false,
      observationOnly: true,
      observationType: 'encrypted_message_edit_undecoded',
      targetMessageId: observation.targetMessageId,
      encryptedEdit: observation.encryptedEdit,
    });
  }

  private extractContextInfo(msg: any): any {
    const message = this.unwrapNestedMessage(msg?.message) || {};
    return (
      message.extendedTextMessage?.contextInfo ||
      message.imageMessage?.contextInfo ||
      message.videoMessage?.contextInfo ||
      message.documentMessage?.contextInfo ||
      message.audioMessage?.contextInfo ||
      message.stickerMessage?.contextInfo ||
      null
    );
  }

  private unwrapNestedMessage(messageRaw: any): any {
    let current = messageRaw;
    for (let i = 0; i < 6; i += 1) {
      if (!current || typeof current !== 'object') return null;
      if (current.ephemeralMessage?.message) {
        current = current.ephemeralMessage.message;
        continue;
      }
      if (current.viewOnceMessage?.message) {
        current = current.viewOnceMessage.message;
        continue;
      }
      if (current.viewOnceMessageV2?.message) {
        current = current.viewOnceMessageV2.message;
        continue;
      }
      if (current.viewOnceMessageV2Extension?.message) {
        current = current.viewOnceMessageV2Extension.message;
        continue;
      }
      if (current.documentWithCaptionMessage?.message) {
        current = current.documentWithCaptionMessage.message;
        continue;
      }
      break;
    }
    return current;
  }

  private extractQuotedMessageText(quotedRaw: any): string | null {
    const message = this.unwrapNestedMessage(quotedRaw);
    if (!message) return null;

    if (typeof message.conversation === 'string' && message.conversation.trim()) {
      return message.conversation;
    }
    if (typeof message.extendedTextMessage?.text === 'string' && message.extendedTextMessage.text.trim()) {
      return message.extendedTextMessage.text;
    }
    if (message.imageMessage) {
      const caption = String(message.imageMessage.caption || '');
      return caption || '[Image]';
    }
    if (message.videoMessage) {
      const caption = String(message.videoMessage.caption || '');
      return caption || '[Video]';
    }
    if (message.documentMessage) {
      const caption = String(message.documentMessage.caption || '');
      return caption || '[Document]';
    }
    if (message.audioMessage) return '[Voice Message]';
    if (message.stickerMessage) return '[Sticker]';
    return null;
  }

  private isCompleteQuotedMessage(quotedRaw: any): boolean {
    const message = this.unwrapNestedMessage(quotedRaw);
    if (!message || typeof message !== 'object' || Object.keys(message).length === 0) return false;
    for (const kind of ['imageMessage', 'videoMessage', 'audioMessage', 'documentMessage', 'stickerMessage']) {
      if (message[kind] !== undefined) {
        return Boolean(message[kind]) && Object.keys(message[kind]).length > 0;
      }
    }
    return true;
  }

  private async backfillQuotedMessage(
    chatJid: string,
    messageId: string,
    participant: string | undefined,
    quotedMessage: any,
  ): Promise<void> {
    if (!this.isCompleteQuotedMessage(quotedMessage)) return;
    try {
      if (await this.referenceStore.has(chatJid, messageId)) return;
      await this.persistMessageReference(chatJid, messageId, {
        key: { remoteJid: chatJid, id: messageId, fromMe: false, participant },
        message: quotedMessage,
      });
    } catch (error) {
      this.reportReferenceFailure(error);
    }
  }

  private async buildReplyMeta(msg: any, chatJid: string): Promise<{
    replyToMessageId?: string;
    replyToParticipantJid?: string;
    replyToText?: string;
    replyToMedia?: InboundMedia;
  }> {
    const context = this.extractContextInfo(msg) || {};
    const replyToMessageIdRaw = String(context.stanzaId || '').trim();
    const replyToParticipantJidRaw = normalizeJid(String(context.participant || ''));
    const replyToTextRaw = this.extractQuotedMessageText(context.quotedMessage);

    const replyToMessageId = replyToMessageIdRaw || undefined;
    const replyToParticipantJid = replyToParticipantJidRaw || undefined;
    const replyToText = replyToTextRaw || undefined;

    if (replyToMessageId && context.quotedMessage) {
      await this.backfillQuotedMessage(
        chatJid,
        replyToMessageId,
        replyToParticipantJid,
        context.quotedMessage,
      );
    }

    let replyToMedia: InboundMedia | undefined;
    if (replyToMessageId && context.quotedMessage) {
      const quotedMsg = this.unwrapNestedMessage(context.quotedMessage);
      if (quotedMsg?.imageMessage) {
        replyToMedia = await this.persistQuotedImage(
          chatJid,
          replyToMessageId,
          replyToParticipantJid,
          quotedMsg,
        );
      }
    }

    return { replyToMessageId, replyToParticipantJid, replyToText, replyToMedia };
  }

  private async persistQuotedImage(
    chatJid: string,
    quotedMessageId: string,
    quotedParticipant: string | undefined,
    quotedMessage: any,
  ): Promise<InboundMedia | undefined> {
    if (!this.sock || !quotedMessage?.imageMessage) return undefined;

    const imageMessage = quotedMessage.imageMessage;
    const mimeType = typeof imageMessage.mimetype === 'string' ? imageMessage.mimetype : undefined;
    const declaredSize =
      typeof imageMessage.fileLength === 'number'
        ? imageMessage.fileLength
        : typeof imageMessage.fileLength === 'string'
          ? Number(imageMessage.fileLength)
          : undefined;
    if (declaredSize && Number.isFinite(declaredSize) && declaredSize > QUOTED_IMAGE_MAX_BYTES) {
      return undefined;
    }

    const now = new Date();
    const yyyy = String(now.getUTCFullYear());
    const mm = String(now.getUTCMonth() + 1).padStart(2, '0');
    const dd = String(now.getUTCDate()).padStart(2, '0');
    const dayDir = join(this.mediaIncomingDir, yyyy, mm, dd);
    try {
      await ensureDirPrivate(dayDir);
    } catch {
      return undefined;
    }

    const ext = mediaExtension('image', mimeType, undefined);
    const filePath = join(dayDir, `quoted-${quotedMessageId}${ext}`);

    // Reuse cached downloads when the same quoted image comes up twice.
    try {
      const st = await fs.stat(filePath);
      if (st.size > 0) {
        return { kind: 'image', mimeType, path: filePath, bytes: st.size };
      }
    } catch {
      // Not cached — fall through to download.
    }

    const envelope = {
      key: {
        remoteJid: chatJid,
        id: quotedMessageId,
        fromMe: false,
        participant: quotedParticipant,
      },
      message: quotedMessage,
    };

    let buffer: Buffer | null = null;
    for (let attempt = 0; attempt <= INBOUND_IMAGE_RETRY_DELAYS_MS.length; attempt += 1) {
      try {
        const downloaded = await downloadMediaMessage(
          envelope as any,
          'buffer',
          {},
          {
            logger: pino({ level: 'silent' }),
            reuploadRequest: this.sock.updateMediaMessage,
          },
        );
        buffer = decodeDownloadedMedia(downloaded);
      } catch {
        if (attempt >= INBOUND_IMAGE_RETRY_DELAYS_MS.length) {
          return undefined;
        }
      }
      if (buffer && buffer.length > 0) break;
      const backoffMs = INBOUND_IMAGE_RETRY_DELAYS_MS[attempt];
      if (backoffMs && backoffMs > 0) {
        await sleep(backoffMs);
      }
    }
    if (!buffer || buffer.length === 0) return undefined;
    if (buffer.length > QUOTED_IMAGE_MAX_BYTES) return undefined;

    try {
      await fs.writeFile(filePath, buffer);
      try {
        await fs.chmod(filePath, 0o600);
      } catch {
        // chmod may be unsupported on some filesystems.
      }
    } catch {
      return undefined;
    }

    return {
      kind: 'image',
      mimeType,
      path: filePath,
      bytes: buffer.length,
      sha256: mediaSha256(buffer),
    };
  }

  private extractMentionMeta(msg: any, text: string): {
    mentionedJids: string[];
    mentionedBot: boolean;
    replyToBot: boolean;
  } {
    const context = this.extractContextInfo(msg) || {};
    const mentionedRaw = Array.isArray(context.mentionedJid) ? context.mentionedJid : [];
    const mentionedJids = mentionedRaw
      .map((jid: unknown) => normalizeJid(String(jid || '')))
      .filter((jid: string) => jid.length > 0);

    let mentionedBot = false;
    for (const jid of mentionedJids) {
      if (this.selfJids.has(jid)) {
        mentionedBot = true;
        break;
      }
      const token = jidUserToken(jid);
      if (token && this.selfTokens.has(token)) {
        mentionedBot = true;
        break;
      }
    }

    if (!mentionedBot) {
      MENTION_TOKEN_PATTERN.lastIndex = 0;
      for (const match of text.matchAll(MENTION_TOKEN_PATTERN)) {
        const token = match?.[1] || '';
        if (token && this.selfTokens.has(token)) {
          mentionedBot = true;
          break;
        }
      }
    }

    const replyParticipant = normalizeJid(String(context.participant || ''));
    const replyToBot = replyParticipant ? this.selfJids.has(replyParticipant) : false;
    return { mentionedJids, mentionedBot, replyToBot };
  }

  private extractMessageTextAndMedia(msg: any): { text: string | null; media?: InboundMedia } {
    const message = this.unwrapNestedMessage(msg?.message);
    if (!message) return { text: null };

    if (typeof message.conversation === 'string' && message.conversation.trim()) {
      return { text: message.conversation };
    }

    if (typeof message.extendedTextMessage?.text === 'string' && message.extendedTextMessage.text.trim()) {
      return { text: message.extendedTextMessage.text };
    }

    if (message.imageMessage) {
      const caption = String(message.imageMessage.caption || '');
      return {
        text: caption || '[Image]',
        media: {
          kind: 'image',
          mimeType: message.imageMessage.mimetype,
          ...providerMediaMetadata(message.imageMessage),
        },
      };
    }

    if (message.videoMessage) {
      const caption = String(message.videoMessage.caption || '');
      return {
        text: caption || '[Video]',
        media: {
          kind: 'video',
          mimeType: message.videoMessage.mimetype,
          fileName: message.videoMessage.fileName,
          ...providerMediaMetadata(message.videoMessage),
        },
      };
    }

    if (message.audioMessage) {
      return {
        text: '[Voice Message]',
        media: {
          kind: 'audio',
          mimeType: message.audioMessage.mimetype,
          fileName: message.audioMessage.fileName,
          ...providerMediaMetadata(message.audioMessage),
        },
      };
    }

    if (message.documentMessage) {
      const caption = String(message.documentMessage.caption || '');
      return {
        text: caption || '[Document]',
        media: {
          kind: 'document',
          mimeType: message.documentMessage.mimetype,
          fileName: message.documentMessage.fileName,
          ...providerMediaMetadata(message.documentMessage),
        },
      };
    }

    if (message.stickerMessage) {
      return {
        text: '[Sticker]',
        media: {
          kind: 'sticker',
          mimeType: message.stickerMessage.mimetype,
          ...providerMediaMetadata(message.stickerMessage),
        },
      };
    }

    return { text: null };
  }

  private resolveQr(qr: string): void {
    this.latestQr = qr;
    this.latestQrAt = nowMs();
    for (const waiter of this.qrWaiters) waiter(qr);
    this.qrWaiters.clear();
  }

  private resolveConnected(connected: boolean): void {
    for (const waiter of this.connectWaiters) waiter(connected);
    this.connectWaiters.clear();
  }

  /**
   * Hand one provider batch to inbound handling in WhatsApp's send order.
   *
   * A media message is emitted only after its download, so handling messages in parallel
   * let a later text overtake earlier voice notes (seen after the 2026-12-01 reconnect: a
   * request to summarize voice notes was answered before they arrived). Each chat is a
   * chain: a message waits for the previous one of its chat, at most
   * INBOUND_ORDER_WAIT_MS, so a stuck download delays the chat but never stalls it.
   */
  dispatchInboundBatch(messages: any[]): Promise<void>[] {
    const ordered = messages
      .map((msg, index) => ({ msg, index, at: providerSeconds(msg) }))
      .sort((a, b) => a.at - b.at || a.index - b.index)
      .map(({ msg }) => msg);
    const runs: Promise<void>[] = [];
    for (const msg of ordered) {
      // Votes are counted here and never become events: they carry voter identities.
      if (normalizeMessageContent(msg?.message)?.pollUpdateMessage) {
        void this.handlePollVote(msg).catch((err) =>
          this.options.onError(`poll_vote_failed: ${safeErrorMessage(err)}`));
        continue;
      }
      runs.push(this.enqueueInboundInChatOrder(msg));
    }
    return runs;
  }

  private enqueueInboundInChatOrder(msg: any): Promise<void> {
    const chat = String(msg?.key?.remoteJid || '');
    const previous = this.inboundChains.get(chat);
    const run = (async () => {
      if (previous) {
        await Promise.race([previous.catch(() => undefined), sleep(this.inboundOrderWaitMs)]);
      }
      await this.handleInboundMessage(msg);
    })();
    this.inboundChains.set(chat, run);
    const forget = () => {
      if (this.inboundChains.get(chat) === run) this.inboundChains.delete(chat);
    };
    // A failure stays an unhandled rejection, exactly as before the chain existed.
    void run.then(forget, (err) => {
      forget();
      throw err;
    });
    return run;
  }

  private async handleInboundMessage(msg: any): Promise<void> {
    if (!this.acceptingProviderEvents) return;
    const remoteJidRaw = String(msg?.key?.remoteJid || '');
    if (!remoteJidRaw || remoteJidRaw === 'status@broadcast' || remoteJidRaw.endsWith('@newsletter')) return;

    const chatJid = normalizeJid(remoteJidRaw);
    if (!chatJid) return;

    const messageId = String(msg?.key?.id || '').trim();
    const membershipAction = MEMBERSHIP_STUB_ACTIONS.get(msg?.messageStubType);
    const isGroupMembershipStub = Boolean(membershipAction && chatJid.endsWith('@g.us') && chatJid.length <= 128);
    if (!messageId && !membershipAction) return;
    const fromMe = Boolean(msg?.key?.fromMe);
    const sentByBridge = fromMe && this.wasOutboundSelfMessage(chatJid, messageId);
    if (!isGroupMembershipStub && shouldIgnoreFromMeInbound(fromMe, this.options.acceptFromMe, sentByBridge)) return;

    if (messageId) {
      this.storeInboundForQuote(chatJid, messageId, msg);
      await this.persistMessageReference(chatJid, messageId, msg);
    }

    if (isGroupMembershipStub) {
      const participants = membershipParticipants(msg?.messageStubParameters);
      if (participants) {
        const actor = membershipParticipant(msg?.key?.participant ?? msg?.participant, msg?.key?.participantAlt);
        const seconds = msg?.messageTimestamp == null ? NaN : Number(msg.messageTimestamp);
        const providerTimestampMs = Number.isFinite(seconds) && seconds >= 0 ? seconds * 1000 : null;
        await this.captureMembershipChange('stub', {
          chatJid, action: membershipAction, participants,
          ...(actor.lid || actor.phoneJid ? { actor } : {}),
          providerTimestampMs, ...(messageId ? { messageId } : {}), stubType: msg.messageStubType,
        }, `stub:${messageId || randomUUID()}`);
      }
    }
    if (!messageId || isGroupMembershipStub) return;

    const extracted = this.extractMessageTextAndMedia(msg);
    const encryptedObservation = this.encryptedEditObservation(msg);
    const providerContent = JSON.stringify({
      text: extracted.text,
      media: extracted.media,
      encryptedObservation,
      timestamp: msg?.messageTimestamp ?? null,
      participant: msg?.key?.participant ?? msg?.participant ?? null,
      fromMe: Boolean(msg?.key?.fromMe),
    });
    const dedupeKey = createHash('sha1')
      .update(`${chatJid}:${messageId}:${providerContent}`)
      .digest('hex');
    const task = this.admitDedupeEvent(
      dedupeKey,
      () => encryptedObservation
        ? this.processEncryptedMessageObservation(msg, chatJid, messageId, encryptedObservation)
        : this.processInboundMessage(msg, remoteJidRaw, chatJid, messageId),
      () => {
        this.droppedInboundDuplicates += 1;
      },
    );
    if (task) await task;
  }

  private async processInboundMessage(
    msg: any,
    remoteJidRaw: string,
    chatJid: string,
    messageId: string,
  ): Promise<void> {
    const isGroup = chatJid.endsWith('@g.us');
    const participantJid = resolveParticipantJid(msg, remoteJidRaw, isGroup);
    const senderId = jidUserToken(participantJid || chatJid);

    const extracted = this.extractMessageTextAndMedia(msg);
    if (!extracted.text) return;
    let inboundMedia = extracted.media;
    if (inboundMedia?.kind === 'image') {
      try {
        inboundMedia = await this.persistInboundImage(msg, messageId, inboundMedia);
      } catch (err) {
        this.lastError = safeErrorMessage(err);
        this.options.onError(`inbound_media_save_failed: ${this.lastError}`);
      }
    } else if (inboundMedia?.kind === 'audio') {
      try {
        inboundMedia = await this.persistInboundAudio(msg, messageId, inboundMedia);
      } catch (err) {
        this.lastError = safeErrorMessage(err);
        this.options.onError(`inbound_media_save_failed: ${this.lastError}`);
      }
    } else if (inboundMedia?.kind === 'video') {
      try {
        inboundMedia = await this.persistInboundVideo(msg, messageId, inboundMedia);
      } catch (err) {
        this.lastError = safeErrorMessage(err);
        this.options.onError(`inbound_media_save_failed: ${this.lastError}`);
      }
    } else if (inboundMedia?.kind === 'sticker') {
      try {
        inboundMedia = await this.persistInboundSticker(msg, messageId, inboundMedia);
      } catch (err) {
        this.lastError = safeErrorMessage(err);
        this.options.onError(`inbound_media_save_failed: ${this.lastError}`);
      }
    } else if (inboundMedia?.kind === 'document') {
      try {
        inboundMedia = await this.persistInboundDocument(msg, messageId, inboundMedia);
      } catch (err) {
        this.lastError = safeErrorMessage(err);
        this.options.onError(`inbound_media_save_failed: ${this.lastError}`);
      }
    }

    const mention = this.extractMentionMeta(msg, extracted.text);
    const reply = await this.buildReplyMeta(msg, chatJid);
    const tsRaw = msg?.messageTimestamp;
    const timestamp = typeof tsRaw === 'number' ? tsRaw : Number(tsRaw || 0);

    if (this.options.readReceipts !== false && this.sock) {
      void this.sock.readMessages([msg.key]).catch((err: unknown) => {
        this.lastError = safeErrorMessage(err);
        this.options.onError(`read_receipt_failed: ${this.lastError}`);
      });
    }

    this.lastMessageAt = nowMs();

    await this.options.onMessage({
      messageId,
      chatJid,
      participantJid,
      senderId,
      senderPhoneJid: this.phoneJidForParticipant(participantJid),
      lidConflict: this.isLidConflict(participantJid),
      senderName: (msg.pushName || '').trim() || undefined,
      isGroup,
      text: extracted.text,
      timestamp: Number.isFinite(timestamp) ? timestamp : Math.floor(nowMs() / 1000),
      mentionedJids: mention.mentionedJids,
      mentionedBot: mention.mentionedBot,
      replyToBot: mention.replyToBot,
      replyToMessageId: reply.replyToMessageId,
      replyToParticipantJid: reply.replyToParticipantJid,
      replyToText: reply.replyToText,
      replyToMedia: reply.replyToMedia,
      media: inboundMedia,
    });
  }

  private registerInboundMessageHandler(): void {
    this.sock.ev.on('groups.update', (updates: any[]) => {
      // Stamp the entire batch before yielding: fetch() can return while delivery awaits.
      const observations = updates.map(update => {
        // Baileys full fetches (including dirty-group refresh) emit current metadata.
        // Stub notifications have an own author field, even when its value is undefined.
        const snapshot = Array.isArray(update?.participants) && !Object.hasOwn(update, 'author');
        const observedAtMs = snapshot ? this.groupMetadataSnapshotTime(update, 'emitted') : nowMs();
        return { update, snapshot, observedAtMs };
      });
      void (async () => {
        for (const { update, snapshot, observedAtMs } of observations) {
          await this.handleGroupUpdate(update, snapshot, observedAtMs);
        }
      })().catch((err) => this.options.onError(`group_metadata_failed: ${safeErrorMessage(err)}`));
    });
    this.sock.ev.on('group-participants.update', (update: any) => this.handleParticipantUpdate(update));
    this.sock.ev.on('messages.upsert', ({ messages, type }: { messages: any[]; type: string }) => {
      if (type !== 'notify' && type !== 'append') return;
      this.dispatchInboundBatch(messages ?? []);
    });
  }

  private async connectOnce(): Promise<void> {
    const logger = pino({ level: 'silent' });
    await ensureAuthSecurity(this.options.authDir);

    const { state, saveCreds } = await useMultiFileAuthState(this.options.authDir);

    this.updateSelfIds(state);

    this.sock = makeWASocket({
      auth: {
        creds: state.creds,
        keys: makeCacheableSignalKeyStore(state.keys, logger),
      },
      version: await resolveWhatsAppWebVersion(),
      logger,
      printQRInTerminal: false,
      browser: WHATSAPP_BROWSER,
      syncFullHistory: false,
      markOnlineOnConnect: true,
      getMessage: (key: any) => this.getMessage(key),
    });

    let closedResolve: ((reason: unknown) => void) | null = null;
    const closed = new Promise<unknown>((resolve) => {
      closedResolve = resolve;
    });

    if (this.sock.ws && typeof this.sock.ws.on === 'function') {
      this.sock.ws.on('error', (err: Error) => {
        this.lastError = safeErrorMessage(err);
        this.options.onError(this.lastError);
      });
    }

    this.sock.ev.on('creds.update', async () => {
      await saveCreds();
      await ensureAuthSecurity(this.options.authDir);
    });

    this.sock.ev.on('connection.update', (update: any) => {
      const { connection, lastDisconnect, qr } = update;

      if (qr) {
        qrcode.generate(qr, { small: true });
        this.options.onQR(qr);
        this.resolveQr(qr);
      }

      if (connection === 'open') {
        this.connected = true;
        this.reconnectAttempts = 0;
        this.scheduleHealthyReset();
        this.lastError = undefined;
        // Keep this companion marked online to reduce phone push notifications.
        void this.sock.sendPresenceUpdate('available').catch((err: unknown) => {
          this.lastError = safeErrorMessage(err);
        });
        this.options.onStatus('connected');
        this.resolveConnected(true);
        // Build LID→phone cache from group metadata (non-blocking).
        void this.refreshLidCache();
      }

      if (connection === 'close') {
        const statusCode = (lastDisconnect?.error as Boom)?.output?.statusCode;
        this.connected = false;
        this.lastDisconnectStatus = typeof statusCode === 'number' ? statusCode : undefined;
        this.cycleCloseCode = this.lastDisconnectStatus;
        this.clearHealthyTimer();
        this.options.onStatus('disconnected', {
          statusCode: this.lastDisconnectStatus,
        });
        this.resolveConnected(false);
        if (closedResolve) {
          closedResolve(lastDisconnect?.error ?? new Error('connection closed'));
          closedResolve = null;
        }
      }
    });

    // Signal subscriptions. They only emit journal evidence and never touch the inbound
    // message path; each handler is isolated so one bad event cannot break the others.
    this.sock.ev.on('messages.update', (updates: any[]) => {
      for (const update of updates ?? []) {
        try {
          const chatJid = normalizeJid(String(update?.key?.remoteJid || ''));
          const messageId = String(update?.key?.id || '').trim();
          if (!chatJid || !messageId) continue;
          const status = String(update?.update?.status ?? update?.status ?? '').toUpperCase();
          if (status && status !== 'READ' && status !== 'PLAYED' && status !== 'DELIVERY') {
            // Other statuses are not our business.
          }
          if (status === 'READ' || status === 'PLAYED' || status === 'DELIVERY') {
            this.emitSignal('receipt', `${messageId}:${status}`, {
              chatJid,
              messageId,
              status: status === 'DELIVERY' ? 'delivered' : status.toLowerCase(),
              timestamp: Number(update?.update?.messageTimestamp ?? 0) || undefined,
            });
            continue;
          }
          if (update?.update?.message === null || update?.update?.messageStubType !== undefined) {
            this.emitSignal('delete', messageId, { chatJid, messageId });
            continue;
          }
          const edited = update?.update?.message?.editedMessage?.message;
          if (edited) {
            const payload = this.extractEditPayload(update);
            if (payload) {
              const identity = deriveEditSignalIdentity(payload);
              if (identity) this.emitSignal('edit', identity, payload);
            }
          }
        } catch (err) {
          this.lastError = err instanceof Error ? err.message : String(err);
          this.options.onError(`signal_update_failed: ${this.lastError}`);
        }
      }
    });

    this.sock.ev.on('messages.delete', (event: any) => {
      try {
        const keys = Array.isArray(event?.keys) ? event.keys : [];
        for (const key of keys) {
          const chatJid = normalizeJid(String(key?.remoteJid || ''));
          const messageId = String(key?.id || '').trim();
          if (!chatJid || !messageId) continue;
          this.emitSignal('delete', messageId, { chatJid, messageId });
        }
        // A bulk delete is deliberately not interpreted as a thread wipe: without a target
        // id there is nothing to journal, and guessing one would be worse than nothing.
      } catch (err) {
        this.lastError = err instanceof Error ? err.message : String(err);
        this.options.onError(`signal_delete_failed: ${this.lastError}`);
      }
    });

    this.sock.ev.on('messages.reaction', (events: any[]) => this.handleReactionEvents(events));

    this.sock.ev.on('message-receipt.update', (updates: any[]) => {
      for (const update of updates ?? []) {
        try {
          const chatJid = normalizeJid(String(update?.key?.remoteJid || ''));
          const messageId = String(update?.key?.id || '').trim();
          if (!chatJid || !messageId) continue;
          const receipt = update?.receipt ?? {};
          const recipientJid = String(receipt?.userJid || receipt?.participant || '').trim();
          const type = String(receipt?.receiptType || receipt?.type || 'read').toLowerCase();
          if (!['read', 'read-self', 'played', 'delivered'].includes(type)) continue;
          this.emitSignal('receipt', `${messageId}:${recipientJid}:${type}`, {
            chatJid,
            messageId,
            recipientJid: normalizeJid(recipientJid) || recipientJid,
            status: type === 'read-self' ? 'read' : type,
          });
        } catch (err) {
          this.lastError = err instanceof Error ? err.message : String(err);
          this.options.onError(`signal_receipt_failed: ${this.lastError}`);
        }
      }
    });

    this.registerInboundMessageHandler();

    await closed;
  }

  private handleReactionEvents(events: any[]): void {
    for (const event of events ?? []) {
      try {
        const chatJid = normalizeJid(String(event?.key?.remoteJid || ''));
        const targetMessageId = String(event?.key?.id || '').trim();
        if (!chatJid || !targetMessageId) continue;
        const reactionKey = event?.reaction?.key;
        const participant = String(reactionKey?.participant || '').trim();
        const senderJid = participant || (reactionKey?.fromMe === true
          ? [...this.selfJids].find((jid) => jid.endsWith('@s.whatsapp.net')) || ''
          : chatJid.endsWith('@g.us') ? '' : String(reactionKey?.remoteJid || chatJid).trim());
        const normalizedSender = normalizeJid(senderJid) || senderJid;
        const emoji = String(event?.reaction?.text || '').trim();
        this.emitSignal('reaction', `${targetMessageId}:${normalizedSender}:${emoji}`, {
          chatJid,
          targetMessageId,
          senderId: normalizedSender,
          emoji,
          removed: emoji.length === 0,
        });
      } catch (err) {
        this.lastError = err instanceof Error ? err.message : String(err);
        this.options.onError(`signal_reaction_failed: ${this.lastError}`);
      }
    }
  }

  async sendText(
    to: string,
    text: string,
    replyToMessageId?: string,
    mentions?: string[],
    clientMessageId?: string,
    historyMentionsResolved = false,
  ): Promise<{
    to: string;
    messageId?: string;
    providerMessageId?: string;
    clientMessageId?: string;
  }> {
    if (!this.sock || !this.connected) {
      throw new Error('Not connected');
    }
    if (!validHistoryMentions({ historyMentionsResolved, mentions })) throw new Error('Unresolved history mention');
    const quoted = await this.resolveQuotedMessage(to, replyToMessageId);
    const { jids: translatedMentions, textReplacements } = this.translateMentions(historyMentionsResolved ? mentions : normalizeMentions(mentions), historyMentionsResolved);
    let finalText = limitText(text, 8_000);
    for (const [lidToken, phoneToken] of textReplacements) {
      finalText = finalText.replaceAll(`@${lidToken}`, `@${phoneToken}`);
    }
    const message: { text: string; mentions?: string[] } = { text: finalText };
    if (translatedMentions?.length) {
      message.mentions = translatedMentions;
    }
    const sent = await this.sock.sendMessage(to, message, {
      ...(quoted ? { quoted } : {}),
      ...(clientMessageId ? { messageId: clientMessageId } : {}),
    });
    this.rememberOutboundSelfMessage(to, sent);
    return sendResult(to, sent, clientMessageId);
  }

  async forwardMessage(input: ForwardMessageInput): Promise<BridgeForwardResult> {
    if (!this.sock || !this.connected) {
      throw new Error('Not connected');
    }
    const sourceChatJid = normalizeJid(input.sourceChatJid);
    const sourceMessageId = String(input.sourceMessageId || '').trim();
    if (!sourceChatJid || !sourceMessageId) {
      throw forwardUnavailable('native forward source unavailable');
    }

    let source: any;
    try {
      source = await this.referenceStore.get(sourceChatJid, sourceMessageId);
    } catch (error) {
      this.reportReferenceFailure(error);
      throw forwardUnavailable('native forward source unavailable');
    }
    if (!source?.message) throw forwardUnavailable('native forward source unavailable');

    const sent = await this.sock.sendMessage(
      input.to,
      { forward: source },
      input.clientMessageId ? { messageId: input.clientMessageId } : {},
    );
    this.rememberOutboundSelfMessage(input.to, sent);
    const provenance = sent?.message ? 'sent' : 'source';
    const body = sent?.message ? sent : source;
    const extracted = this.extractMessageTextAndMedia(body);
    const unwrapped = this.unwrapNestedMessage(body.message);
    const captionNode = unwrapped?.imageMessage || unwrapped?.videoMessage || unwrapped?.documentMessage;
    const caption = typeof captionNode?.caption === 'string' ? captionNode.caption : null;
    // Reuse the native formatter, then the wire whitelist; never include provider ciphertext/keys.
    const media = extracted.media ? Object.fromEntries(Object.entries(extracted.media).filter(
      ([key, value]) => (MEDIA_METADATA_FIELDS as readonly string[]).includes(key) && value !== undefined,
    )) : null;
    return { ...sendResult(input.to, sent, input.clientMessageId), content: {
      text: extracted.media ? null : extracted.text, caption, media,
      forwarded: true, sourceChatJid, sourceMessageId, provenance,
    } };
  }

  async sendMedia(
    input: SendMediaInput,
  ): Promise<{
    to: string;
    mimeType: string;
    bytes: number;
    messageId?: string;
    providerMessageId?: string;
    clientMessageId?: string;
  }> {
    if (!this.sock || !this.connected) {
      throw new Error('Not connected');
    }

    if (!validHistoryMentions(input as unknown as Record<string, unknown>)) throw new Error('Unresolved history mention');
    const quoted = await this.resolveQuotedMessage(input.to, input.replyToMessageId);
    const media = await loadMediaSource(input, {
      allowedLocalMediaRoots: [this.mediaOutgoingDir],
    });
    const kind = mediaKindFromMime(media.mimeType);
    let caption = input.caption ? limitText(input.caption, 2_000) : undefined;
    const translated = caption ? this.translateMentions(input.historyMentionsResolved ? input.mentions : normalizeMentions(input.mentions), input.historyMentionsResolved) : undefined;
    const mentions = translated?.jids;
    const sendOptions = {
      ...(quoted ? { quoted } : {}),
      ...(input.clientMessageId ? { messageId: input.clientMessageId } : {}),
    };
    let sent: any;
    if (caption && translated?.textReplacements.size) {
      for (const [lidToken, phoneToken] of translated.textReplacements) {
        caption = caption.replaceAll(`@${lidToken}`, `@${phoneToken}`);
      }
    }

    if (input.asSticker && media.mimeType === 'image/webp') {
      // Stickers carry no caption or mentions; WhatsApp shows them without text.
      const payload = { sticker: media.buffer, mimetype: media.mimeType };
      sent = await this.sock.sendMessage(input.to, payload, sendOptions);
      this.rememberOutboundSelfMessage(input.to, sent);
    } else if (kind === 'image') {
      const payload = { image: media.buffer, caption, mimetype: media.mimeType, mentions };
      sent = await this.sock.sendMessage(input.to, payload, sendOptions);
      this.rememberOutboundSelfMessage(input.to, sent);
    } else if (kind === 'video') {
      const payload = { video: media.buffer, caption, mimetype: media.mimeType, mentions };
      sent = await this.sock.sendMessage(input.to, payload, sendOptions);
      this.rememberOutboundSelfMessage(input.to, sent);
    } else if (kind === 'audio') {
      const payload = { audio: media.buffer, ptt: true, mimetype: media.mimeType };
      sent = await this.sock.sendMessage(input.to, payload, sendOptions);
      this.rememberOutboundSelfMessage(input.to, sent);
    } else {
      const payload = {
        document: media.buffer,
        fileName: media.fileName || 'file',
        caption,
        mimetype: media.mimeType,
        mentions,
      };
      sent = await this.sock.sendMessage(input.to, payload, sendOptions);
      this.rememberOutboundSelfMessage(input.to, sent);
    }

    const ids = sendResult(input.to, sent, input.clientMessageId);
    return {
      ...ids,
      mimeType: media.mimeType,
      bytes: media.buffer.length,
    };
  }

  async sendPoll(input: SendPollInput): Promise<BridgePollResult> {
    if (!this.sock || !this.connected) {
      throw new Error('Not connected');
    }

    const options = input.options.map((x) => String(x).trim()).filter((x) => x.length > 0);
    if (options.length < 2) {
      throw new Error('Poll requires at least 2 options');
    }

    const poll = {
      name: limitText(input.question, 512),
      values: options.slice(0, 12),
      selectableCount: Math.max(1, Math.min(12, input.maxSelections ?? 1)),
    };
    // Baileys adds fields such as toAnnouncementGroup to the poll it is given; send a copy
    // so the result keeps exactly the fields validateOutboundResult accepts.
    const sent = await this.sock.sendMessage(
      input.to, { poll: { ...poll, values: [...poll.values] } },
      input.clientMessageId ? { messageId: input.clientMessageId } : undefined,
    );
    this.rememberOutboundSelfMessage(input.to, sent);
    await this.rememberPoll(input.to, sent, poll.values);

    return { ...sendResult(input.to, sent, input.clientMessageId), options: options.length, poll };
  }

  /** Keep only what decrypting votes needs: the poll's secret and option names. */
  private async rememberPoll(to: string, sent: any, options: string[]): Promise<void> {
    const secret = sent?.message?.messageContextInfo?.messageSecret;
    const pollId = String(sent?.key?.id || '').trim();
    if (!pollId || !(secret instanceof Uint8Array)) return;
    try {
      await this.pollStore.remember({ chatJid: normalizeJid(to), pollId, secret, options });
    } catch (err) {
      // The poll is already sent; without a reference its results are just unavailable.
      this.options.onError(`poll_reference_failed: ${safeErrorMessage(err)}`);
    }
  }

  /** Counts for one poll this bridge sent into that chat; no voter identities. */
  async lookupPollResults(input: {
    chatJid: string; pollId: string; forget?: boolean;
  }): Promise<{ status: 'found'; results: PollResults } | { status: 'unknown' }> {
    const chatJid = normalizeJid(input.chatJid);
    const results = await this.pollStore.results(chatJid, input.pollId);
    if (!results) return { status: 'unknown' };
    if (input.forget) await this.pollStore.forget(chatJid, input.pollId);
    return { status: 'found', results };
  }

  /** Count a vote on one of this bridge's polls; votes on other polls are dropped. */
  private async handlePollVote(msg: any): Promise<void> {
    if (!this.acceptingProviderEvents) return;
    const update = normalizeMessageContent(msg?.message)?.pollUpdateMessage;
    if (!update) return;
    const chatJid = normalizeJid(String(msg?.key?.remoteJid || ''));
    const pollId = String(update.pollCreationMessageKey?.id || '').trim();
    const vote = update.vote;
    if (!chatJid || !pollId || !vote?.encPayload || !vote?.encIv) return;
    if (!(await this.pollStore.knows(chatJid, pollId))) return;
    const key = msg.key || {};
    const voterJids = key.fromMe
      ? [...this.selfJids]
      : [key.participant, key.participantAlt, key.remoteJid, key.remoteJidAlt]
        .map((jid) => normalizeJid(String(jid || '')))
        .filter((jid) => jid && !jid.endsWith('@g.us'));
    const timestamp = Number(update.senderTimestampMs ?? 0);
    const counted = await this.pollStore.recordVote({
      chatJid,
      pollId,
      encPayload: vote.encPayload,
      encIv: vote.encIv,
      voterJids,
      creatorJids: [...this.selfJids],
      senderTimestampMs: Number.isFinite(timestamp) ? timestamp : 0,
    });
    if (!counted) this.options.onError('poll_vote_undecryptable');
  }

  async react(
    input: ReactInput,
  ): Promise<{
    chatJid: string;
    messageId: string;
    outboundMessageId?: string;
    providerMessageId?: string;
    clientMessageId?: string;
  }> {
    if (!this.sock || !this.connected) {
      throw new Error('Not connected');
    }

    let key = {
      remoteJid: input.chatJid,
      id: input.messageId,
      fromMe: Boolean(input.fromMe),
      participant: input.participantJid,
    };
    if (normalizeJid(input.chatJid).endsWith('@g.us')) {
      const sourceKey = (await this.resolveQuotedMessage(input.chatJid, input.messageId))?.key;
      const participant = normalizeJid(String(sourceKey?.participant || ''));
      if (
        normalizeJid(String(sourceKey?.remoteJid || '')) !== normalizeJid(input.chatJid) ||
        sourceKey?.id !== input.messageId ||
        typeof sourceKey?.fromMe !== 'boolean' ||
        (!sourceKey.fromMe && (!participant || participant.endsWith('@g.us')))
      ) {
        throw new Error('group reaction target unavailable');
      }
      key = sourceKey;
    }

    const sent = await this.sock.sendMessage(
      input.chatJid,
      {
        react: {
          text: input.emoji,
          key,
        },
      },
      input.clientMessageId ? { messageId: input.clientMessageId } : undefined,
    );

    const ids = sendResult(input.chatJid, sent, input.clientMessageId);
    return {
      chatJid: input.chatJid,
      messageId: input.messageId,
      outboundMessageId: ids.providerMessageId || ids.clientMessageId,
      providerMessageId: ids.providerMessageId,
      clientMessageId: ids.clientMessageId,
    };
  }

  async deleteMessage(
    input: DeleteMessageInput,
  ): Promise<{ chatJid: string; messageId: string }> {
    if (!this.sock || !this.connected) {
      throw new Error('Not connected');
    }

    const chatJid = normalizeJid(input.chatJid);
    const messageId = String(input.messageId || '').trim();
    if (!chatJid || !messageId) {
      throw new Error('Delete message requires chatJid and messageId');
    }

    await this.sock.sendMessage(chatJid, {
      delete: {
        remoteJid: chatJid,
        fromMe: true,
        id: messageId,
      },
    });

    return { chatJid, messageId };
  }

  async updatePresence(input: PresenceUpdateInput): Promise<{ state: PresenceState; chatJid?: string }> {
    if (!this.sock || !this.connected) {
      throw new Error('Not connected');
    }

    const needsChatJid = input.state === 'composing' || input.state === 'paused' || input.state === 'recording';
    if (needsChatJid && !input.chatJid) {
      throw new Error(`Presence state '${input.state}' requires chatJid`);
    }

    // Some deployments/states can stall presence ACKs; don't block bridge responses indefinitely.
    const sendOp = (async (): Promise<void> => {
      if (input.chatJid) {
        await this.sock.sendPresenceUpdate(input.state, input.chatJid);
      } else {
        await this.sock.sendPresenceUpdate(input.state);
      }
    })();
    void sendOp.catch((err: unknown) => {
      this.lastError = safeErrorMessage(err);
      this.options.onError(`presence_update_failed: ${this.lastError}`);
    });
    await Promise.race([sendOp, sleep(1500)]);

    return { state: input.state, chatJid: input.chatJid };
  }

  async listGroups(ids?: string[]): Promise<GroupMetadataResult[]> {
    if (!this.sock || !this.connected) {
      throw new Error('Not connected');
    }

    const all = await this.sock.groupFetchAllParticipating();
    const results: GroupMetadataResult[] = [];

    for (const [jid, meta] of Object.entries(all || {})) {
      const normalized = normalizeJid(String(jid));
      if (!normalized) continue;

      const data = meta as any;
      const result: GroupMetadataResult = {
        normalizedId: normalized,
        id: String(data.id || normalized),
        subject: String(data.subject || '').trim(),
        subjectOwner: data.subjectOwner ? String(data.subjectOwner) : undefined,
        subjectTime: typeof data.subjectTime === 'number' ? data.subjectTime : undefined,
        desc: data.desc ? String(data.desc).trim() : undefined,
        descOwner: data.descOwner ? String(data.descOwner) : undefined,
        descTime: typeof data.descTime === 'number' ? data.descTime : undefined,
        descId: data.descId ? String(data.descId) : undefined,
        creation: typeof data.creation === 'number' ? data.creation : undefined,
        owner: data.owner ? String(data.owner) : undefined,
        size: typeof data.size === 'number' ? data.size : undefined,
        participants: Array.isArray(data.participants) ? data.participants : undefined,
        isCommunity: typeof data.isCommunity === 'boolean' ? data.isCommunity : undefined,
        isParentGroup: typeof data.isParentGroup === 'boolean' ? data.isParentGroup : undefined,
        isAnnounceGrpRestrict: typeof data.isAnnounceGrpRestrict === 'boolean' ? data.isAnnounceGrpRestrict : undefined,
        isMemberGroup: typeof data.isMemberGroup === 'boolean' ? data.isMemberGroup : undefined,
        restrict: typeof data.restrict === 'boolean' ? data.restrict : undefined,
        announce: typeof data.announce === 'boolean' ? data.announce : undefined,
        ephemeralDuration: typeof data.ephemeralDuration === 'number' ? data.ephemeralDuration : undefined,
        ephemeralSettingTimestamp: typeof data.ephemeralSettingTimestamp === 'number' ? data.ephemeralSettingTimestamp : undefined,
        inviteCode: data.inviteCode ? String(data.inviteCode) : undefined,
        defaultInviteExpiration: typeof data.defaultInviteExpiration === 'number' ? data.defaultInviteExpiration : undefined,
        inviteLinkPreventJoin: typeof data.inviteLinkPreventJoin === 'boolean' ? data.inviteLinkPreventJoin : undefined,
        participantAdInfo: data.participantAdInfo,
        groupSet: data.groupSet,
        groupTypes: data.groupTypes,
        linkedParent: data.linkedParent ? String(data.linkedParent) : undefined,
        groupMetadata: data.groupMetadata,
      };

      results.push(result);
    }

    const wanted = (ids || []).map((x) => normalizeJid(String(x))).filter((x) => x.length > 0);
    const selected = wanted.length > 0
      ? results.filter((r) => wanted.includes(r.normalizedId))
      : results;

    return selected.filter((x) => x.subject.length > 0);
  }

  async loginStart(opts: { force?: boolean; timeoutMs?: number } = {}): Promise<{
    started: boolean;
    qr?: string;
    connected: boolean;
    status: string;
  }> {
    if (this.connected && !opts.force) {
      return { started: false, connected: true, status: 'already_connected' };
    }

    if (!this.running) {
      await this.start();
    }
    // The owner asked to link: that is the explicit go-ahead a needs_human hold waits for.
    this.resetBudget();

    const maxQrAgeMs = 120_000;
    if (this.latestQr && nowMs() - this.latestQrAt <= maxQrAgeMs) {
      return {
        started: true,
        qr: this.latestQr,
        connected: this.connected,
        status: 'qr_ready',
      };
    }

    const timeoutMs = Math.max(2_000, Math.min(120_000, opts.timeoutMs ?? 30_000));
    const qr = await this.waitForQr(timeoutMs);
    return {
      started: true,
      qr,
      connected: this.connected,
      status: 'qr_ready',
    };
  }

  async loginWait(opts: { timeoutMs?: number } = {}): Promise<{ connected: boolean; status: string }> {
    if (this.connected) {
      return { connected: true, status: 'connected' };
    }

    const timeoutMs = Math.max(2_000, Math.min(300_000, opts.timeoutMs ?? 120_000));
    const connected = await this.waitForConnected(timeoutMs);
    return {
      connected,
      status: connected ? 'connected' : 'timeout',
    };
  }

  private waitForQr(timeoutMs: number): Promise<string> {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.qrWaiters.delete(onQr);
        reject(new Error('Timed out waiting for QR'));
      }, timeoutMs);

      const onQr = (qr: string) => {
        clearTimeout(timer);
        this.qrWaiters.delete(onQr);
        resolve(qr);
      };

      this.qrWaiters.add(onQr);
    });
  }

  private waitForConnected(timeoutMs: number): Promise<boolean> {
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        this.connectWaiters.delete(onConnected);
        resolve(false);
      }, timeoutMs);

      const onConnected = (connected: boolean) => {
        if (!connected) return;
        clearTimeout(timer);
        this.connectWaiters.delete(onConnected);
        resolve(true);
      };

      this.connectWaiters.add(onConnected);
    });
  }

  async logout(): Promise<{ loggedOut: boolean }> {
    if (!this.sock) {
      return { loggedOut: false };
    }
    try {
      await this.sock.logout();
    } catch {
      // Ignore: connection might already be gone.
    }
    try {
      this.sock.end(undefined);
    } catch {
      // Ignore.
    }
    this.connected = false;
    return { loggedOut: true };
  }

  health(): WhatsAppHealth {
    return {
      connected: this.connected,
      running: this.running,
      reconnectAttempts: this.reconnectAttempts,
      lastDisconnectStatus: this.lastDisconnectStatus,
      lastError: this.lastError,
      lastMessageAt: this.lastMessageAt,
      droppedInboundDuplicates: this.droppedInboundDuplicates,
      dedupeCacheSize: this.recentInbound.size,
      hold: this.budget?.hold,
      attemptsLastHour: this.budget?.attemptsWithin(3_600_000),
      attemptsLastDay: this.budget?.attemptsWithin(24 * 3_600_000),
    };
  }

  async stop(): Promise<void> {
    this.stopIntake();

    if (this.loopTask) {
      await Promise.race([this.loopTask, sleep(1_000)]);
      this.loopTask = null;
    }

    await this.drainProviderEvents();
    this.sock = null;
  }
}
