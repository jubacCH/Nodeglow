'use client';

import type { ReactNode } from 'react';
import { Card, CardHeader } from '@/components/ui/Card';
import { BigNumber } from '@/components/ui/BigNumber';
import { KV, KVGrid, fixed, formatDate, isNum } from './parts';

interface SpeedtestData {
  /** null when that direction was not measured. Older readings stored 0 instead. */
  download_mbps: number | null;
  upload_mbps: number | null;
  ping_ms: number | null;
  server_name: string;
  server_location: string;
  isp: string;
  timestamp: string;
  /** Which tool measured. Absent in readings taken before Nodeglow recorded it. */
  tool?: 'ookla' | 'speedtest-cli';
  server_id?: string;
  /** Distance to the server; only speedtest-cli reports it. */
  server_distance_km?: number | null;
}

function SpeedCard({ label, value, unit, note }: {
  label: string; value: number | null | undefined; unit: string; note?: ReactNode;
}) {
  return (
    <Card padding="md">
      {/* null means the tool did not produce a usable reading. Showing "—"
          is honest; showing a number that was never measured is not. */}
      <BigNumber size="md" label={label} value={fixed(value)} unit={unit} />
      {note && <p className="mt-2 text-meta text-fg-2">{note}</p>}
    </Card>
  );
}

/** Why there is no ping, so a bare dash is not the whole answer. */
function pingNote(data: SpeedtestData): ReactNode {
  if (isNum(data.ping_ms)) return null;
  if (data.tool === 'speedtest-cli') {
    return (
      <>
        Not measured: speedtest-cli could not test latency against these servers. The Ookla CLI measures it
        (own builds with <code className="font-mono">BUNDLE_OOKLA=1</code>).
      </>
    );
  }
  return 'Not measured: the speedtest tool returned no usable latency.';
}

/** A bandwidth reading, or null if the direction was not measured (older readings: 0). */
function bandwidth(v: number | null | undefined): number | null {
  return isNum(v) && v > 0 ? v : null;
}

const NOT_MEASURED = 'Not measured: the speedtest tool reported no transfer in this direction.';

export function SpeedtestDetail({ data }: { data: SpeedtestData }) {
  const distance = isNum(data.server_distance_km) ? `${Math.round(data.server_distance_km)} km` : null;
  const download = bandwidth(data.download_mbps);
  const upload = bandwidth(data.upload_mbps);
  // Without a latency test speedtest-cli picks a server by distance alone and
  // the bandwidth then depends on a long path. Pinning a close one helps.
  const pinHint = data.tool === 'speedtest-cli' && !isNum(data.ping_ms);
  return (
    <div className="space-y-6">
      {/* Speed cards */}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
        <SpeedCard label="Download" value={download} unit="Mbps" note={download === null ? NOT_MEASURED : null} />
        <SpeedCard label="Upload" value={upload} unit="Mbps" note={upload === null ? NOT_MEASURED : null} />
        <SpeedCard label="Ping" value={data.ping_ms} unit="ms" note={pingNote(data)} />
      </div>

      {/* Server info */}
      <Card as="section">
        <CardHeader title="Connection details" />
        <KVGrid>
          <KV label="Server">{data.server_name}</KV>
          <KV label="Location">{data.server_location}</KV>
          {data.server_id ? <KV label="Server ID" mono>{data.server_id}</KV> : null}
          {distance ? <KV label="Distance">{distance}</KV> : null}
          <KV label="ISP">{data.isp}</KV>
          <KV label="Tested">{formatDate(data.timestamp)}</KV>
        </KVGrid>
        {pinHint && (
          <p className="mt-4 text-meta text-fg-2">
            speedtest-cli chose this server without a latency test, so it may be far away. For more meaningful
            download and upload readings, enter the ID of a server close to you as Server ID in the integration
            settings (<code className="font-mono">docker compose exec nodeglow speedtest-cli --secure --list</code> lists them, nearest
            first).
          </p>
        )}
      </Card>
    </div>
  );
}
