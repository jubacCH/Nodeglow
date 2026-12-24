import { useQuery } from '@tanstack/react-query';
import { get } from '@/lib/api';
import type { IntegrationConfig, IntegrationSnapshot } from '@/types';

export function useIntegrations(
  type?: string,
  opts: { enabled?: boolean; refetchInterval?: number | false } = {},
) {
  return useQuery({
    queryKey: ['integrations', type],
    queryFn: () => get<IntegrationConfig[]>(`/api/v1/integrations${type ? `?type=${type}` : ''}`),
    enabled: opts.enabled ?? true,
    refetchInterval: opts.refetchInterval,
  });
}

export function useIntegration(id: number) {
  return useQuery({
    queryKey: ['integration', id],
    queryFn: () => get<IntegrationSnapshot>(`/api/v1/integrations/${id}`),
    enabled: id > 0,
    refetchInterval: 60_000,
  });
}

export interface ConfigField {
  key: string;
  label: string;
  field_type: string;
  placeholder: string;
  required: boolean;
  default: string | number | boolean;
  options: { value: string; label: string }[] | null;
}

export interface IntegrationFields {
  type: string;
  display_name: string;
  description: string;
  fields: ConfigField[];
}

/** Config schema and display name of an integration type. Rarely changes. */
export function useIntegrationFields(type: string) {
  return useQuery({
    queryKey: ['integration-fields', type],
    queryFn: () => get<IntegrationFields>(`/api/integration/${type}/fields`),
    enabled: !!type,
    staleTime: 5 * 60_000,
  });
}

/**
 * The type's display name ("NetBox"); the capitalised slug only while the
 * schema is loading or could not be fetched.
 */
export function integrationDisplayName(type: string, fields?: Pick<IntegrationFields, 'display_name'> | null): string {
  return fields?.display_name || (type ? type.charAt(0).toUpperCase() + type.slice(1) : '');
}
