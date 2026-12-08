import test from 'node:test';
import assert from 'node:assert/strict';
import { Miniflare } from 'miniflare';
import { getDashboardRouteSummaries, handleRouteReport, handleServerRoutes } from '../src/handlers/routes.js';
import { generateToken } from '../src/middleware/auth.js';

const target = '192.0.2.20';
const measuredAt = Date.now();
const publicSite = { is_public: 'true' };
const privateSite = { is_public: 'false' };
const transit = { ip: '192.0.2.10', rtt: 12.35, asn: 'AS4134' };
const trace = {
  status: 'reached',
  endpoint: 'AS4134 · Guilin',
  hops: [{ ip: '10.0.0.1' }, transit, { ip: target, rtt: 30.5 }]
};
const carriers = { ct: trace, cu: trace, cm: trace };
const snapshot = { target, measuredAt, routes: { forward: carriers, reverse: carriers } };

test('route snapshots preserve node visibility, sanitize visitor IPs and reject older writes', async () => {
  const miniflare = new Miniflare({
    modules: true,
    script: 'export default { fetch() { return new Response("OK"); } }',
    d1Databases: { DB: 'server-routes-test' }
  });
  try {
    const db = await miniflare.getD1Database('DB');
    const env = { DB: db, API_SECRET: 'test-agent-secret' };
    await db.prepare('CREATE TABLE servers (id TEXT PRIMARY KEY, is_hidden TEXT)').run();
    await db.prepare("INSERT INTO servers VALUES ('visible', '0'), ('hidden', '1')").run();
    const read = (id, settings, headers) => handleServerRoutes(
      new Request(`https://example.test/api/server/routes?id=${id}`, { headers }), env, settings
    );
    const write = (id, data = snapshot, secret = env.API_SECRET) => handleRouteReport(
      new Request(`https://example.test/route-report?id=${id}`, {
        method: 'POST', headers: { Authorization: `Bearer ${secret}` }, body: JSON.stringify(data)
      }), env
    );

    assert.deepEqual(await getDashboardRouteSummaries(db, ['visible']), new Map());
    assert.equal(await (await read('visible', publicSite)).json(), null, 'D1 can start without the snapshot table');
    assert.equal((await read('visible', privateSite)).status, 401);
    assert.equal((await read('hidden', publicSite)).status, 404);
    assert.equal((await write('visible', snapshot, 'wrong-secret')).status, 401);
    assert.equal((await write('visible', { ...snapshot, routes: {} })).status, 400);
    assert.equal((await write('missing')).status, 404);
    assert.equal((await write('visible')).status, 200);
    assert.equal((await write('hidden')).status, 200);
    assert.equal((await write('visible', { ...snapshot, measuredAt: measuredAt - 1 })).status, 200);
    assert.equal((await write('visible', { ...snapshot, excess: 'x'.repeat(65_536) })).status, 413);

    const summaries = await getDashboardRouteSummaries(db, ['visible']);
    assert.deepEqual([...summaries.keys()], ['visible']);
    assert.equal(summaries.get('visible').measuredAt, measuredAt);
    assert.deepEqual(summaries.get('visible').routes.forward.ct, {
      status: 'reached', asns: ['4134'], endpointAsn: '4134', city: 'Guilin'
    });
    assert.doesNotMatch(JSON.stringify([...summaries.values()]), /192\.0\.2|target|\bhops\b/);


    const visitorResponse = await read('visible', publicSite);
    assert.equal(visitorResponse.headers.get('Cache-Control'), 'private, no-store');
    const visitor = await visitorResponse.json();
    assert.equal(visitor.measuredAt, measuredAt);
    assert.equal(visitor.target, undefined);
    assert.deepEqual(visitor.routes.forward.ct.hops.map(hop => hop.ip), [null, '192.0.2.x', null]);
    const app = await (await read('hidden', { ...privateSite, app_password: 'test-app-secret' }, {
      'X-App-Password': 'test-app-secret'
    })).json();
    assert.equal(app.target, undefined);
    assert.equal(app.routes.forward.ct.hops[1].rtt, transit.rtt);
    const jwt = await generateToken(env, privateSite);
    const admin = await (await read('hidden', privateSite, { Authorization: `Bearer ${jwt}` })).json();
    assert.equal(admin.target, target);
    assert.equal(admin.routes.forward.ct.hops[2].ip, target);

    await db.prepare("DELETE FROM servers WHERE id = 'visible'").run();
    assert.equal((await read('visible', publicSite)).status, 404);
    assert.equal(await db.prepare("SELECT snapshot FROM server_route_snapshots WHERE server_id = 'visible'").first(), null);
  } finally {
    await miniflare.dispose();
  }
});
