import { checkAuth, hasAppPasswordAccess, simpleAuthResponse } from '../middleware/auth.js';
import { createBadRequestResponse, createErrorResponse, createNotFoundResponse, createSuccessResponse, createUnauthorizedResponse, AppError } from '../utils/errors.js';

const carriers = ['ct', 'cu', 'cm'];
const directions = ['forward', 'reverse'];
const statuses = new Set(['reached', 'partial', 'timeout', 'unavailable', 'rateLimited', 'error']);
const readHeaders = { 'Cache-Control': 'private, no-store' };
const maxReportBytes = 64 * 1024;
const createSnapshotTable = `CREATE TABLE IF NOT EXISTS server_route_snapshots (
  server_id TEXT PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
  measured_at INTEGER NOT NULL,
  snapshot TEXT NOT NULL
)`;

function ipv4(value) {
  if (typeof value !== 'string' || !/^(?:\d{1,3}\.){3}\d{1,3}$/.test(value)) return null;
  const octets = value.split('.').map(Number);
  return octets.every(octet => octet < 256) ? octets.join('.') : null;
}

function maskAddress(address, target) {
  if (!address || address === target) return null;
  const [a, b, c] = address.split('.').map(Number);
  if (a === 0 || a === 10 || a === 127 || a >= 224 ||
      (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254) ||
      (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)) return null;
  return `${a}.${b}.${c}.x`;
}

function label(value, maxLength = 72) {
  return typeof value === 'string' ? value.replace(/[\u0000-\u001f\u007f]/g, '').trim().slice(0, maxLength) : '';
}

function normalizeTrace(trace) {
  if (!statuses.has(trace?.status) || !Array.isArray(trace.hops) || trace.hops.length > 30) return null;
  const hops = trace.hops.map((hop, i) => {
    const ip = ipv4(hop?.ip);
    const rtt = hop?.rtt;
    const asn = label(hop?.asn, 12).replace(/^AS/i, '');
    return {
      ttl: i + 1,
      ip,
      rtt: ip && typeof rtt === 'number' && rtt >= 0 && rtt <= 60000 ? rtt : null,
      asn: /^\d{1,10}$/.test(asn) ? asn : '',
      location: label(hop?.location)
    };
  });
  return { status: trace.status, endpoint: label(trace.endpoint), hops };
}

function normalizeSnapshot(data) {
  const target = ipv4(data?.target);
  const measuredAt = data?.measuredAt;
  if (!target || !Number.isSafeInteger(measuredAt) || measuredAt <= 0 || measuredAt > Date.now() + 300_000) return null;
  const routes = {};
  for (const direction of directions) {
    routes[direction] = {};
    for (const carrier of carriers) {
      const trace = normalizeTrace(data.routes?.[direction]?.[carrier]);
      if (!trace) return null;
      routes[direction][carrier] = trace;
    }
  }
  return { target, measuredAt, routes };
}

async function readReport(request) {
  if (!request.body || Number(request.headers.get('Content-Length')) > maxReportBytes) {
    throw new AppError('Invalid route report size', 413);
  }
  const reader = request.body.getReader();
  const buffer = new Uint8Array(maxReportBytes);
  let length = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    if (length + value.byteLength > buffer.length) {
      await reader.cancel();
      throw new AppError('Route report too large', 413);
    }
    buffer.set(value, length);
    length += value.byteLength;
  }
  try {
    return JSON.parse(new TextDecoder().decode(buffer.subarray(0, length)));
  } catch {
    throw new AppError('Invalid route report JSON', 400);
  }
}

export async function handleRouteReport(request, env) {
  if (!env.API_SECRET || request.headers.get('Authorization') !== `Bearer ${env.API_SECRET}`) {
    return createUnauthorizedResponse('Invalid secret');
  }
  const id = new URL(request.url).searchParams.get('id');
  if (!id) return createBadRequestResponse('Missing ID');
  try {
    const snapshot = normalizeSnapshot(await readReport(request));
    if (!snapshot) return createBadRequestResponse('Invalid route report');
    if (!await env.DB.prepare('SELECT id FROM servers WHERE id = ?').bind(id).first()) {
      return createNotFoundResponse('Server not found');
    }
    await env.DB.prepare(createSnapshotTable).run();
    await env.DB.prepare(`
      INSERT INTO server_route_snapshots (server_id, measured_at, snapshot)
      SELECT id, ?, ? FROM servers WHERE id = ?
      ON CONFLICT(server_id) DO UPDATE SET measured_at = excluded.measured_at, snapshot = excluded.snapshot
      WHERE excluded.measured_at > server_route_snapshots.measured_at
    `).bind(snapshot.measuredAt, JSON.stringify(snapshot), id).run();
    return createSuccessResponse({ ok: true }, readHeaders);
  } catch (error) {
    return createErrorResponse(error, !(error instanceof AppError));
  }
}

function isSnapshotTableMissing(error) {
  return /no such table: (?:main\.)?server_route_snapshots\b/i.test(error.message);
}

function summarizeTrace(trace, direction) {
  const endpoint = direction === 'forward'
    ? /^AS(\d{1,10})(?: · (.+))?$/.exec(trace.endpoint)
    : /^ipv4\.sha-(\d{1,10})\.endpoint\.nxtrace\.org$/.exec(trace.endpoint);
  return {
    status: trace.status,
    asns: [...new Set(trace.hops.map(hop => hop.asn).filter(Boolean))],
    endpointAsn: endpoint?.[1] ?? null,
    city: direction === 'forward' ? endpoint?.[2] ?? null : null
  };
}

function summarizeSnapshot(snapshot) {
  return {
    measuredAt: snapshot.measuredAt,
    routes: Object.fromEntries(directions.map(direction => [
      direction,
      Object.fromEntries(carriers.map(carrier => [
        carrier, summarizeTrace(snapshot.routes[direction][carrier], direction)
      ]))
    ]))
  };
}

export async function getDashboardRouteSummaries(db, serverIds) {
  const summaries = new Map();
  const chunkSize = 90; // D1 accepts at most 100 bound parameters per statement.
  try {
    for (let offset = 0; offset < serverIds.length; offset += chunkSize) {
      const chunk = serverIds.slice(offset, offset + chunkSize);
      const { results } = await db.prepare(
        `SELECT server_id, snapshot FROM server_route_snapshots WHERE server_id IN (${chunk.map(() => '?').join(',')})`
      ).bind(...chunk).all();
      for (const row of results) {
        summaries.set(row.server_id, summarizeSnapshot(JSON.parse(row.snapshot)));
      }
    }
  } catch (error) {
    if (!isSnapshotTableMissing(error)) console.warn('[Routes] Failed to read dashboard summaries', error.message);
  }
  return summaries;
}

export async function handleServerRoutes(request, env, sys) {
  const isLoggedIn = await checkAuth(request, env, sys);
  const canViewPrivate = isLoggedIn || hasAppPasswordAccess(request, sys);
  if (sys.is_public !== 'true' && !canViewPrivate) return simpleAuthResponse();
  const id = new URL(request.url).searchParams.get('id');
  if (!id) return createBadRequestResponse('Missing ID');
  try {
    let row;
    try {
      row = await env.DB.prepare(`
        SELECT servers.is_hidden, server_route_snapshots.snapshot FROM servers
        LEFT JOIN server_route_snapshots ON servers.id = server_route_snapshots.server_id
        WHERE servers.id = ?
      `).bind(id).first();
    } catch (error) {
      // Existing deployments create this table with their first route report.
      if (!isSnapshotTableMissing(error)) throw error;
      row = await env.DB.prepare('SELECT is_hidden FROM servers WHERE id = ?').bind(id).first();
    }
    if (!row || (!canViewPrivate && String(row.is_hidden) === '1')) {
      return createNotFoundResponse('Server not found');
    }
    if (!row.snapshot) return createSuccessResponse(null, readHeaders);
    const snapshot = JSON.parse(row.snapshot);
    if (!isLoggedIn) {
      const { target } = snapshot;
      delete snapshot.target;
      for (const direction of directions) {
        for (const trace of Object.values(snapshot.routes[direction])) {
          for (const hop of trace.hops) hop.ip = maskAddress(hop.ip, target);
        }
      }
    }
    return createSuccessResponse(snapshot, readHeaders);
  } catch (error) {
    return createErrorResponse(error);
  }
}
