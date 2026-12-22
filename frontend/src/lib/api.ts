import axios from "axios";

export const API_BASE_URL =
  import.meta.env.VITE_API_BASE_URL || "http://localhost:8000";

export const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: 10000,
  headers: {
    Accept: "application/json",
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
