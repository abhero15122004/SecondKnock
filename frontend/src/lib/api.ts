import axios from "axios";

export const API_BASE_URL =
  import.meta.env.VITE_API_BASE_URL || "http://localhost:8000";

export const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: 10000,
  headers: {
    Accept: "application/json",
    // This value is readable in the browser, so it is not a user login.
    ...(import.meta.env.VITE_APP_API_KEY
      ? { "X-API-Key": import.meta.env.VITE_APP_API_KEY }
      : {}),
  },
});

export interface HealthResponse {
  status: string;
  timestamp: string;
  application: {
    status: string;
    name: string;
    environment: string;
  };
  database: {
    connected: boolean;
    status: string;
    database: string | null;
    error?: string;
  };
  integrations: {
    tms_configured: boolean;
    tms_status: string;
  };
}

export async function fetchHealth(): Promise<HealthResponse> {
  const response = await apiClient.get<HealthResponse>("/health", {
    // Allow 503 degraded responses to be inspected directly.
    validateStatus: (status) => status === 200 || status === 503,
  });
  return response.data;
}

// --- Types -------------------------------------------------------------------

export type Language = "en" | "hi" | "hinglish" | "ta";
export type TurnStatus = "processing" | "idle" | "human_takeover" | "opted_out";
export type OperationStatus = "IN_PROGRESS" | "SUCCEEDED" | "FAILED" | "UNKNOWN";
export type ActionType =
  | "reattempt"
  | "address_update"
  | "prepaid"
  | "rto"
  | "opt_out"
  | "no_reply"
  | "close_politely"
  | "redirect"
  | "no_promise";

export interface MessageAccepted {
  message_id: string;
  status: TurnStatus;
}

export interface ChatMessage {
  message_id: string;
  role: "customer" | "agent" | "human_operator";
  content: string;
  language: string | null;
  timestamp: string;
}

export interface Extracted {
  intent: string | null;
  entities: Record<string, string | number | null> | null;
  outcome: { action: ActionType; success: boolean; detail: string | null } | null;
}

export interface ChatHistory {
  awb: string;
  conversation_id: string | null;
  turn_status: TurnStatus;
  turn_error: string | null;
  messages: ChatMessage[];
  extracted: Extracted;
}

export interface Shipment {
  id?: string;
  awb: string;
  brand_id?: string | null;
  brand_name?: string | null;
  status?: string | null;
  reason_code?: string | null;
  payment_mode?: string | null;
  cod_amount?: number | null;
  attempt_no?: number | null;
  city?: string | null;
  pincode?: string | null;
  preferred_language?: string | null;
  opted_out?: boolean;
  created_at?: string;
  metadata?: { reason_code?: string; provisional?: boolean } | null;
}

export interface ShipmentListItem extends Shipment {
  /** Escalated, or taken over by a person. */
  needs_human: boolean;
  conversation: {
    conversation_id: string;
    status: string | null;
    language: string | null;
    updated_at: string | null;
    turn_status: TurnStatus;
  } | null;
}

export interface ShipmentPage {
  items: ShipmentListItem[];
  total: number;
  limit: number;
  skip: number;
  database_connected: boolean;
}

export interface ShipmentFilters {
  awb?: string;
  brand_id?: string;
  ndr_reason?: string;
  language?: string;
  status?: string;
  needs_human?: boolean;
  /** Only shipments with a chat, latest activity first. */
  has_chat?: boolean;
  date_from?: string;
  date_to?: string;
  limit?: number;
  skip?: number;
}

export interface TimelineEntry {
  id?: string;
  stage: string;
  metadata: Record<string, unknown> | null;
  created_at: string;
}

export interface TmsOperation {
  idempotency_key: string | null;
  operation_type: string;
  status: OperationStatus;
  reconciled: boolean | null;
  attempt_count: number | null;
  last_error: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface ShipmentDetail extends Omit<ChatHistory, "awb"> {
  data: Shipment;
  timeline: TimelineEntry[];
  tms_operations: TmsOperation[];
}

export interface SyncResult {
  fetched: number;
  created: number;
  updated: number;
  invalid: number;
  out_of_scope: number;
  next_page: number | null;
  /** Counts in the TMS. Null or absent when only part of the list was read. */
  tms_open?: number | null;
  tms_closed?: number | null;
  /** Open NDRs in the TMS that are not stored yet. */
  missing?: number | null;
}

export interface CountItem {
  name: string;
  value: number;
}

export interface Metrics {
  total_ndrs: number;
  contacted_count: number;
  resolved_count: number;
  rescued_count: number;
  rescued_pct: number;
  avg_resolution_minutes: number | null;
  median_resolution_minutes: number | null;
  escalations: number;
  estimated_cost_inr: number;
  /** 0 when nothing was rescued yet. */
  cost_per_rescue_inr: number;
  ndr_reasons: CountItem[];
  outcomes: CountItem[];
  languages: CountItem[];
}

export interface BrandConfig {
  brand_id: string;
  name: string;
  tone: string;
  allowed_actions: ActionType[];
  languages: Language[];
}

export type BrandConfigUpdate = Partial<
  Pick<BrandConfig, "tone" | "allowed_actions" | "languages">
>;

// --- Helpers -----------------------------------------------------------------

/** AWB format accepted by the chat endpoints. */
export const AWB_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

/** Turn any request failure into a sentence that can be shown to the user. */
export function getErrorMessage(error: unknown): string {
  if (!axios.isAxiosError(error)) return "Something went wrong. Please try again.";
  if (!error.response) {
    return error.code === "ECONNABORTED"
      ? "The backend took too long to respond. Please try again."
      : `Cannot reach the backend at ${API_BASE_URL}.`;
  }
  if (error.response.status === 401) {
    return "The backend refused the API key. Check that VITE_APP_API_KEY matches APP_API_KEY.";
  }
  const message = (error.response.data as { message?: unknown } | undefined)?.message;
  return typeof message === "string"
    ? message
    : `The backend returned an error (${error.response.status}).`;
}

export function isNotFound(error: unknown): boolean {
  return axios.isAxiosError(error) && error.response?.status === 404;
}

/** True when the backend has no such route at all, as opposed to a missing record. */
export function isMissingEndpoint(error: unknown): boolean {
  if (!axios.isAxiosError(error) || !error.response) return false;
  const hasMessage = Boolean((error.response.data as { message?: unknown } | undefined)?.message);
  return error.response.status === 405 || (error.response.status === 404 && !hasMessage);
}

function withoutEmpty(filters: ShipmentFilters): ShipmentFilters {
  return Object.fromEntries(
    Object.entries(filters).filter(([, value]) => value !== undefined && value !== ""),
  );
}

const pathPart = encodeURIComponent;

// --- Chat --------------------------------------------------------------------

/** Pass on the token of a customer link. The backend does not check it yet. */
const chatHeaders = (token?: string) => (token ? { "X-Chat-Token": token } : {});

/** Queue a customer message. The reply arrives later through fetchChatHistory. */
export async function sendChatMessage(
  awb: string,
  content: string,
  language?: Language,
  token?: string,
): Promise<MessageAccepted> {
  const { data } = await apiClient.post<MessageAccepted>(
    `/api/chat/${pathPart(awb)}/message`,
    { content, language, timestamp: new Date().toISOString() },
    { headers: chatHeaders(token) },
  );
  return data;
}

/** Let the agent send the first message. Does nothing when the chat already has messages. */
export async function startChatOutreach(awb: string, token?: string): Promise<ChatHistory> {
  const { data } = await apiClient.post<ChatHistory>(`/api/chat/${pathPart(awb)}/start`, null, {
    headers: chatHeaders(token),
    timeout: 30000, // an AWB that is new to the system is looked up in the TMS first
  });
  return data;
}

export async function fetchChatHistory(awb: string, token?: string): Promise<ChatHistory> {
  const { data } = await apiClient.get<ChatHistory>(`/api/chat/${pathPart(awb)}/history`, {
    headers: chatHeaders(token),
  });
  return data;
}

// --- Operations --------------------------------------------------------------

/** Import all NDRs of every brand, open and closed. Reads only what is new when it can. */
export async function syncNdrEvents(): Promise<SyncResult> {
  const { data } = await apiClient.post<SyncResult>("/api/ops/sync-ndr", null, {
    timeout: 180000, // the first sync reads 40 pages at 28 requests a minute
  });
  return data;
}

export async function fetchShipments(filters: ShipmentFilters = {}): Promise<ShipmentPage> {
  const { data } = await apiClient.get<ShipmentPage>("/api/shipments", {
    params: withoutEmpty(filters),
  });
  return data;
}

export async function fetchShipmentDetail(awb: string): Promise<ShipmentDetail> {
  const { data } = await apiClient.get<ShipmentDetail>(`/api/shipments/${pathPart(awb)}`);
  return data;
}

export async function toggleTakeover(
  awb: string,
  active: boolean,
): Promise<{ awb: string; human_takeover: boolean; turn_status: TurnStatus }> {
  const { data } = await apiClient.post(`/api/shipments/${pathPart(awb)}/takeover`, { active });
  return data;
}

/** Send a reply written by a person. */
export async function sendOperatorReply(
  awb: string,
  content: string,
): Promise<{ message_id: string }> {
  const { data } = await apiClient.post(`/api/shipments/${pathPart(awb)}/reply`, { content });
  return data;
}

/** Reason codes in use, most common first. New codes from the TMS show up by themselves. */
export function reasonCodes(metrics: Metrics | null | undefined): string[] {
  return (metrics?.ndr_reasons ?? []).map(({ name }) => name).filter((name) => name !== "unknown");
}

export async function fetchMetrics(brandId?: string): Promise<Metrics> {
  const { data } = await apiClient.get<Metrics>("/api/metrics", {
    params: { brand_id: brandId || undefined },
  });
  return data;
}

// --- Brands ------------------------------------------------------------------

export async function fetchBrandConfig(brandId: string): Promise<BrandConfig> {
  const { data } = await apiClient.get<BrandConfig>(`/api/brands/${pathPart(brandId)}/config`);
  return data;
}

export async function updateBrandConfig(
  brandId: string,
  payload: BrandConfigUpdate,
): Promise<BrandConfig> {
  const { data } = await apiClient.put<BrandConfig>(
    `/api/brands/${pathPart(brandId)}/config`,
    payload,
  );
  return data;
}
