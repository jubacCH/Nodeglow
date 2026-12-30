/** Shared types for the Nodeglow frontend */

// ── Auth ──
export interface User {
  id: number;
  username: string;
  role: 'admin' | 'editor' | 'readonly';
  /** Installation operator (manages tenants, installation settings). */
  is_operator?: boolean;
}

/** How a user has access to a tenant (GET /api/auth/me). */
export type TenantVia = 'membership' | 'provider_role' | 'operator' | 'support' | string;

/** A tenant the user may switch into. */
export interface TenantAccess {
  id: number;
  name: string;
  role: User['role'];
  via: TenantVia;
}

// ── Hosts ──
/** Options for http/https checks. Defaults reproduce the historical check. */
export interface HttpOptions {
  method: 'GET' | 'HEAD';
  /** "/path?query" appended to the host, or an absolute http(s) URL. */
  url: string | null;
  /** e.g. "200-299,301"; null = any status below 500 counts as up. */
  expected_status: string | null;
  /** Must appear in the body (case-insensitive substring). */
  keyword: string | null;
  /** Must not appear in the body (case-insensitive substring). */
  keyword_absent: string | null;
  timeout: number;
  follow_redirects: boolean;
  verify_tls: boolean;
}

/** The maintenance window currently covering a host. */
export interface MaintenanceWindowRef {
  id: number;
  name: string;
  ends_at: string | null;
}

export interface MaintenanceWindow {
  id: number;
  name: string;
  enabled: boolean;
  kind: 'weekly' | 'once';
  /** 0 = Monday … 6 = Sunday */
  weekdays: number[];
  start_time: string | null;
  duration_minutes: number | null;
  starts_at: string | null;
  ends_at: string | null;
  timezone: string;
  all_hosts: boolean;
  host_ids: number[];
  active: boolean;
  current: { start: string; end: string } | null;
  next: { start: string; end: string } | null;
}

export interface PingHost {
  id: number;
  name: string;
  hostname: string;
  enabled: boolean;
  check_type: string;
  port: number | null;
  latency_threshold_ms: number | null;
  /** Effective state: the manual flag or an active maintenance window. */
  maintenance: boolean;
  /** The manual flag alone (what the toggle changes). */
  maintenance_manual?: boolean;
  maintenance_window?: MaintenanceWindowRef | null;
  maintenance_until: string | null;
  ssl_expiry_days: number | null;
  http_options?: HttpOptions;
  /** Why each failed check failed, e.g. {"https": "status 503"}. */
  check_errors?: Record<string, string> | null;
  source: 'manual' | 'phpipam' | 'proxmox' | 'unifi' | 'agent';
  source_detail: string | null;
  mac_address: string | null;
  parent_id: number | null;
  created_at: string;
  /** Agent responsible for checking this host, or null when the core checks it directly. */
  probe_id?: number | null;
  /** Effective site (B-14) and the site set on the host itself (null = automatic). */
  site_id?: number | null;
  site_set?: number | null;
}

export interface HostStatus {
  id: number;
  name: string;
  hostname: string;
  ip_address?: string | null;
  online: boolean | null;
  latency_ms: number | null;
  check_type: string;
  enabled: boolean;
  maintenance: boolean;
  maintenance_manual?: boolean;
  maintenance_window?: MaintenanceWindowRef | null;
  port_error: boolean;
  check_detail: Record<string, boolean> | null;
  check_errors?: Record<string, string> | null;
  source: string;
  uptime_h24: number | null;
  uptime_d7: number | null;
  uptime_d30: number | null;
  last_seen: string | null;
  /** Agent responsible for checking this host, or null/undefined when the core checks it. */
  probe_id?: number | null;
}

export interface HostDetail extends PingHost {
  // online is nullable: a probe that has gone silent leaves this host's
  // status unknown rather than up or down.
  latest: { online: boolean | null; latency_ms: number | null; timestamp: string } | null;
  port_error: boolean;
  check_detail: Record<string, boolean> | null;
  uptime: { h24: number; d7: number; d30: number };
  heatmap: HeatmapDay[];
}

export interface HeatmapDay {
  date: string;
  pct: number | null;
  color: 'emerald' | 'yellow' | 'red' | 'gray';
}

export interface PingResult {
  id: number;
  host_id: number;
  timestamp: string;
  success: boolean;
  latency_ms: number | null;
}

// ── Agents ──
export interface Agent {
  id: number;
  name: string;
  hostname: string | null;
  platform: string | null;
  arch: string | null;
  agent_version: string | null;
  enabled: boolean;
  online: boolean;
  last_seen: string | null;
  created_at: string;
  cpu_pct: number | null;
  mem_pct: number | null;
  disk_pct: number | null;
  host_id: number | null;
  /** Whether this agent also runs checks for hosts in its own network as a remote probe. */
  is_probe?: boolean;
  /** How often the probe re-checks its assigned hosts, in seconds; null uses the default. */
  probe_interval_seconds?: number | null;
  /** Site of the agent; the hosts its probe checks follow it unless they have their own. */
  site_id?: number | null;
  /** Probes only: whether the probe may install agents (its local deploy.json), with credential names. */
  deploy?: { enabled: boolean; credentials: string[]; arch: string[] } | null;
  /** The agent's self-update keeps failing; null while updates work. */
  update_error?: AgentUpdateError | null;
  /** The agent's clock is off, as its last log batch showed; null while it is right. */
  clock?: AgentClock | null;
}

/** An agent clock that is off by more than the tolerance. */
export interface AgentClock {
  /** Seconds the agent's clock is ahead of the server (negative: behind). */
  offset_seconds: number;
}

/** A self-update that keeps failing, as the agent last reported it. */
export interface AgentUpdateError {
  /** The last error the agent's update check ended with. */
  error: string;
  /** When the consecutive failures began (ISO, UTC). */
  failed_since: string | null;
  /** Failed update checks in a row (one every five minutes). */
  attempts: number | null;
}

/** Last reported state of one watched service on an agent. */
export interface AgentServiceState {
  name: string;
  /** null = the agent has not reported this service yet. */
  state: 'running' | 'stopped' | 'not_found' | 'unknown' | null;
  start_type: string | null;
  /** When the current state was first seen (ISO, UTC). */
  since: string | null;
  /** Consecutive reports the service was stopped / missing. */
  fail_count: number;
  /** Whether an incident is open for it. */
  alerted: boolean;
}

export interface AgentSnapshot {
  agent_id: number;
  timestamp: string;
  cpu_pct: number | null;
  mem_pct: number | null;
  mem_used_mb: number | null;
  mem_total_mb: number | null;
  disk_pct: number | null;
  uptime_s: number | null;
  data_json: Record<string, unknown> | null;
}

// ── Integrations ──
export interface IntegrationConfig {
  id: number;
  type: string;
  name: string;
  enabled: boolean;
  cluster_group: string | null;
  is_standby: boolean;
  created_at: string;
  status: 'ok' | 'error' | 'no_data' | 'standby';
  last_check: string | null;
  error: string | null;
  /** Open integration_alert / integration_failed incidents of this instance. */
  open_incidents?: number;
}

/** An open incident of one integration (detail endpoint). */
export interface IntegrationIncident {
  id: number;
  title: string;
  severity: 'critical' | 'warning' | 'info';
  status: 'open' | 'acknowledged' | 'resolved';
  rule: string;
  created_at: string | null;
}

export interface IntegrationSnapshot {
  id: number;
  entity_type: string;
  entity_id: number;
  cluster_group?: string | null;
  is_standby?: boolean;
  timestamp: string;
  ok: boolean;
  data_json: Record<string, unknown> | null;
  /** Set when data_json comes from an earlier, successful collection. */
  data_timestamp?: string | null;
  error: string | null;
  open_incidents?: IntegrationIncident[];
}

export interface IntegrationMeta {
  label: string;
  color: string;
  url_prefix: string;
  single_instance: boolean;
}

// ── Incidents ──
export interface Incident {
  id: number;
  rule: string;
  title: string;
  severity: 'critical' | 'warning' | 'info';
  status: 'open' | 'acknowledged' | 'resolved';
  summary: string | null;
  created_at: string;
  updated_at: string;
  resolved_at: string | null;
  acknowledged_by: string | null;
  postmortem?: string | null;
  postmortem_generated_at?: string | null;
  feedback?: 'real' | 'noise' | null;
  feedback_at?: string | null;
  feedback_by?: string | null;
}

export interface IncidentEvent {
  id: number;
  incident_id: number;
  timestamp: string;
  event_type: string;
  summary: string;
  detail: string | null;
}

// ── Syslog ──
export interface SyslogMessage {
  timestamp: string;
  severity: number;
  severity_label: string;
  hostname: string;
  source_ip: string;
  app_name: string;
  message: string;
  host_id: number | null;
  tags: string[];
  noise_score: number;
  template_hash: string;
  extracted_fields: Record<string, string>;
  geo_country: string;
  geo_city: string;
}

export interface SyslogSource {
  hostname: string;
  host_id: number | null;
  messages: number;
}

export interface SyslogApp {
  app_name: string;
  messages: number;
}

export interface SyslogSources {
  sources: SyslogSource[];
  /** More senders exist than the list holds. */
  truncated: boolean;
  /** Program names that logged in the range, for the app filter. */
  apps: SyslogApp[];
  /** More program names exist than `apps` holds. */
  apps_truncated: boolean;
}

export interface LogTemplate {
  id: number;
  template_hash: string;
  template: string;
  example: string | null;
  count: number;
  first_seen: string;
  last_seen: string;
  noise_score: number;
  tags: string;
}

// ── Alert Rules ──
export interface AlertRule {
  id: number;
  name: string;
  enabled: boolean;
  source_type: string;
  source_id: number | null;
  /** Display name of the source type ("Proxmox VE"). */
  source_label?: string;
  /** The watched instance or host; null for every source of the type or a removed one. */
  source_name?: string | null;
  field_path: string;
  operator: string;
  threshold: string | null;
  severity: 'critical' | 'warning' | 'info';
  notify_channels: string | null;
  message_template: string | null;
  cooldown_minutes: number;
  required_consecutive: number;
  last_triggered_at: string | null;
  created_at: string;
  /** Why the stored regex cannot be used; the rule is not evaluated until it is changed. */
  pattern_error?: string | null;
}

// ── API Keys ──
export interface ApiKey {
  id: number;
  name: string;
  prefix: string;
  role: 'readonly' | 'editor' | 'admin';
  enabled: boolean;
  last_used: string | null;
  created_at: string | null;
}

// ── WebSocket ──
export interface WsPingUpdate {
  type: 'ping_update';
  ts: string;
  host_id: number;
  name: string;
  online: boolean;
  latency_ms: number | null;
}

export interface WsAgentMetric {
  type: 'agent_metric';
  ts: string;
  agent_id: number;
  agent_name: string;
  cpu_pct: number;
  mem_pct: number;
  disk_pct: number;
}

export type WsMessage = WsPingUpdate | WsAgentMetric;

// ── Dashboard ──
export interface DashboardLayout {
  widgets: WidgetConfig[];
}

export interface WidgetConfig {
  id: string;
  x: number;
  y: number;
  w: number;
  h: number;
  minW?: number;
  minH?: number;
}

// ── Notifications ──
export interface NotificationLog {
  id: number;
  timestamp: string;
  channel: string;
  title: string;
  message: string | null;
  severity: string;
  status: 'sent' | 'failed';
  error: string | null;
}

// ── Digest ──
export interface Digest {
  period_start: string;
  period_end: string;
  incidents: {
    total: number;
    by_severity: Record<string, number>;
    by_status: Record<string, number>;
    mttr_minutes: number | null;
    top: { id: number; title: string; severity: string }[];
  };
  hosts: {
    total: number;
    avg_uptime: number;
    worst: { id: number; name: string; uptime: number; failures: number }[];
  };
  syslog: {
    total: number;
    errors: number;
    top_errors: { template: string; count: number; noise_score?: number }[];
  };
  integrations: {
    name: string;
    type: string;
    success_rate: number | null;
    total_snapshots: number;
    failures: number;
  }[];
  storage_predictions: {
    host: string;
    disk: string;
    days_until_full: number | null;
    current_usage_pct: number | null;
    confidence: number | null;
  }[];
  ssl_expiring: {
    name: string;
    hostname: string;
    days: number;
  }[];
}

// ── Nav Counts ──
export interface NavCounts {
  hosts: number;
  alerts: number;
  rules: number;
  agents: number;
  ssl: number;
  credentials: number;
  integrations: Record<string, number>;
}
