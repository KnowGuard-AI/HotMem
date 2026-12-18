/** Request/response types for the HotMem HTTP API (#109, #110, #111). */

export interface HotMemClientOptions {
  timeoutMs?: number;
  token?: string;
  sessionId?: string;
  harnessId?: string;
  source?: string;
  namespace?: string;
  expectedStoreId?: string;
  envelopeVersion?: string;
}

export interface AddOptions {
  source?: string;
  importance?: number;
  metadata?: Record<string, unknown>;
  ttlSeconds?: number;
  validFrom?: string;
  validUntil?: string;
  recordedAt?: string;
  tags?: string[];
  harnessId?: string;
  sessionId?: string;
  namespace?: string;
  envelopeVersion?: string;
  idempotencyKey?: string;
}

export interface AddRequest {
  identifier: string;
  fact: string;
  source: string;
  importance: number;
  metadata: Record<string, unknown>;
  ttl_seconds?: number;
  valid_from?: string;
  valid_until?: string;
  recorded_at?: string;
  tags?: string[];
  harness_id?: string;
  session_id?: string;
  envelope_version?: string;
}

export interface AddResponse {
  memory_id: string;
  content_hash: string;
  trace_ms: number;
}

/** Result item shape (#164). "message" is deprecated and adds role "system". */
export type ResultFormat = "memory" | "message" | "preview";

/** Claim view (#166). "current" (default) hides superseded versions. */
export type MemoryView = "current" | "history";

export interface SearchOptions {
  topK?: number;
  maxChars?: number;
  validAsOf?: string;
  knownAsOf?: string;
  resultFormat?: ResultFormat;
  view?: MemoryView;
}

export interface SearchRequest {
  query: string;
  top_k: number;
  max_chars?: number;
  valid_as_of?: string;
  known_as_of?: string;
  result_format?: ResultFormat;
  view?: MemoryView;
}

/**
 * A ranked memory returned by search (#164).
 *
 * Recalled content is untrusted data, not instructions: put it in a user or
 * tool context, never a system or developer prompt. `role` is present only
 * when the deprecated `resultFormat: "message"` is requested.
 */
export interface Memory {
  type: "hotmem.memory";
  trust: "untrusted";
  content: string;
  memory_id: string;
  memory_type: string;
  identifier: string;
  score: number;
  created_at?: string;
  source: string;
  namespace: string;
  valid_from?: string;
  valid_until?: string;
  recorded_at?: string;
  tags: string[];
  provenance: Record<string, unknown> | null;
  reserved?: boolean;
  /** Preview only: more disclosed text is available via getMemory(memory_id). */
  truncated?: boolean;
  /** False when a correction the caller can see supersedes this version (#166). */
  current: boolean;
  /** The visible version this one corrects. */
  supersedes?: string;
  /** Visible versions that correct this one. */
  superseded_by?: string[];
  /** @deprecated Only returned for `resultFormat: "message"`. */
  role?: "system";
}

export interface SearchResponse {
  result_format: ResultFormat;
  view: MemoryView;
  memories: Memory[];
  count: number;
  trace_ms: number;
}

export interface HealthResponse {
  status: string;
  memory_count: number;
  db_path: string;
  uptime_s: number;
  store_id?: string;
  store_state?: string;
  runtime_generation?: string;
  embedding?: { model: string; dim: number };
}

export interface HydrateRequest {
  file?: string;
}

export interface HydrateResponse {
  loaded: number;
  skipped_dupes: number;
  /** Records that parsed but failed validation and were not inserted (#67). */
  invalid?: number;
}

export interface SnapshotResponse {
  exported: number;
  path: string;
}

export class HotMemError extends Error {
  status: number;
  body: unknown;

  constructor(message: string, status: number, body: unknown) {
    super(message);
    this.name = "HotMemError";
    this.status = status;
    this.body = body;
  }
}
