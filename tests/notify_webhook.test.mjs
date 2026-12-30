import assert from 'node:assert/strict';
import {generateKeyPairSync, createSign} from 'node:crypto';
import {afterEach, before, describe, it} from 'node:test';
import worker from '../site/_worker.js';

const WEBHOOK_URL = 'https://hooks.example.test/notify';
const WEBHOOK_KEY = 'test-notify-key';
const TEAM = 'brainants.cloudflareaccess.com';
const AUD = '1686dd523af9d12f03fadcf22ca2cb1d0d62bae3b47238ba1bc686e6ef11407b';
const ADMIN_EMAIL = 'roshan@kaamkotha.com';
const PRIVATE_FIELDS = ['contact_email', 'apply_value', 'description', 'ip_hash', 'user_agent'];
const PAYLOAD_KEYS = ['event', 'id', 'title', 'employer', 'industry', 'town', 'country', 'pay_amount', 'pay_period', 'contract_type', 'created_at'];

const JOB = {
  title: 'Kitchen porter',
  industry: 'hospitality',
  employer: 'Example Kitchen',
  country: 'gb',
  town: 'Reading',
  postcode: 'RG1 1AA',
  pay_amount: 12.71,
  pay_period: 'hour',
  hours_per_week: 30,
  contract_type: 'part_time',
  student_friendly: true,
  description: 'We need a kitchen porter to wash dishes, keep the kitchen clean and help the chefs during busy evening service. Training is provided.',
  apply_method: 'email',
  apply_value: 'jobs@example.com',
  contact_email: 'owner@example.com',
  consent: true,
  turnstile_token: 'test-token',
};

const {publicKey, privateKey} = generateKeyPairSync('rsa', {modulusLength: 2048});
const ACCESS_JWK = {...publicKey.export({format: 'jwk'}), kid: 'test-kid', alg: 'RS256', use: 'sig'};

function b64urlJson(obj) {
  return Buffer.from(JSON.stringify(obj)).toString('base64url');
}

function accessJwt(email = ADMIN_EMAIL) {
  const header = b64urlJson({alg: 'RS256', kid: 'test-kid', typ: 'JWT'});
  const now = Math.floor(Date.now() / 1000);
  const payload = b64urlJson({
    aud: AUD, email, exp: now + 3600, iat: now, iss: `https://${TEAM}`,
  });
  const signer = createSign('RSA-SHA256');
  signer.update(`${header}.${payload}`);
  return `${header}.${payload}.${signer.sign(privateKey).toString('base64url')}`;
}

function createDb() {
  const posts = [];
  const logs = [];
  return {
    posts,
    logs,
    prepare(sql) {
      const stmt = {
        sql,
        args: [],
        bind(...args) { this.args = args; return this; },
        async run() {
          if (/INSERT INTO posts/i.test(sql)) {
            const a = this.args;
            posts.push({
              id: a[0], status: a[1], created_at: a[2], title: a[3], industry: a[4], employer: a[5],
              country: a[6], town: a[7], contact_email: a[18], ip_hash: a[19], user_agent: a[20],
            });
          } else if (/INSERT INTO submit_log/i.test(sql)) {
            logs.push({ip_hash: this.args[0], created_at: this.args[1], outcome: this.args[2]});
          }
          return {success: true};
        },
        async first() {
          if (/count\(\*\) AS n FROM submit_log/i.test(sql)) {
            const [ip, since] = this.args;
            return {n: logs.filter(l => l.ip_hash === ip && l.created_at > since).length};
          }
          if (/SELECT \* FROM posts WHERE id=/i.test(sql)) {
            return posts.find(p => p.id === this.args[0]) || null;
          }
          return null;
        },
        async all() { return {results: []}; },
      };
      return stmt;
    },
  };
}

function envFor(db, extra = {}) {
  return {
    DB: db,
    TURNSTILE_SECRET: 'turnstile-test-secret',
    ACCESS_TEAM_DOMAIN: TEAM,
    ACCESS_AUD: AUD,
    ADMIN_EMAILS: ADMIN_EMAIL,
    ...extra,
  };
}

function ctxCollector() {
  const pending = [];
  return {
    pending,
    waitUntil(p) { pending.push(Promise.resolve(p)); },
    async flush() { await Promise.all(pending); },
  };
}

const originalFetch = globalThis.fetch;
const originalError = console.error;

afterEach(() => {
  globalThis.fetch = originalFetch;
  console.error = originalError;
});

function installFetch({turnstileOk = true, webhook} = {}) {
  const calls = [];
  globalThis.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input.url;
    calls.push({url, init, body: init.body});
    if (url.includes('challenges.cloudflare.com/turnstile')) {
      return Response.json({success: turnstileOk});
    }
    if (url.includes('/cdn-cgi/access/certs')) {
      return Response.json({keys: [ACCESS_JWK]});
    }
    if (webhook) return webhook(url, init, calls);
    throw new Error(`unexpected fetch ${url}`);
  };
  return calls;
}

function webhookCalls(calls) {
  return calls.filter(c => !c.url.includes('challenges.cloudflare.com') && !c.url.includes('/cdn-cgi/access/certs'));
}

async function postJob(env, ctx, body = JOB) {
  const req = new Request('https://jobs.kaamkotha.com/api/jobs', {
    method: 'POST',
    headers: {'content-type': 'application/json', 'cf-connecting-ip': '203.0.113.9', 'user-agent': 'notify-test'},
    body: JSON.stringify(body),
  });
  return worker.fetch(req, env, ctx);
}

async function adminReq(path, {method = 'POST', body = '{}', token} = {}) {
  const headers = {'content-type': 'application/json'};
  if (token) headers['cf-access-jwt-assertion'] = token;
  return new Request(`https://jobs.kaamkotha.com${path}`, {method, headers, body: method === 'GET' ? undefined : body});
}

describe('job post webhook', () => {
  before(() => {
    assert.equal(typeof worker.fetch, 'function');
  });

  it('notifies after a public submission is saved as pending', async () => {
    const db = createDb();
    const ctx = ctxCollector();
    const calls = installFetch({
      webhook: async () => new Response('ok', {status: 200}),
    });
    const res = await postJob(envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}), ctx);
    assert.equal(res.status, 201);
    const body = await res.json();
    assert.equal(body.ok, true);
    assert.equal(body.status, 'pending');
    assert.equal(db.posts.length, 1);
    assert.equal(db.posts[0].status, 'pending');
    await ctx.flush();
    const hooks = webhookCalls(calls);
    assert.equal(hooks.length, 1);
    assert.equal(hooks[0].url, WEBHOOK_URL);
    assert.equal(hooks[0].init.method, 'POST');
    assert.equal(hooks[0].init.headers['Content-Type'], 'application/json');
    assert.equal(hooks[0].init.headers.Authorization, `Bearer ${WEBHOOK_KEY}`);
    const payload = JSON.parse(hooks[0].init.body);
    assert.deepEqual(Object.keys(payload), PAYLOAD_KEYS);
    assert.equal(payload.event, 'job_post.created');
    assert.equal(payload.id, body.id);
    assert.equal(payload.title, JOB.title);
    assert.equal(payload.employer, JOB.employer);
    assert.equal(payload.industry, JOB.industry);
    assert.equal(payload.town, JOB.town);
    assert.equal(payload.country, JOB.country);
    assert.equal(payload.pay_amount, JOB.pay_amount);
    assert.equal(payload.pay_period, JOB.pay_period);
    assert.equal(payload.contract_type, JOB.contract_type);
    assert.equal(payload.created_at, db.posts[0].created_at);
    for (const field of PRIVATE_FIELDS) assert.equal(payload[field], undefined);
    const raw = hooks[0].init.body;
    assert.equal(raw.includes(JOB.contact_email), false);
    assert.equal(raw.includes(JOB.apply_value), false);
    assert.equal(raw.includes(JOB.description), false);
  });

  it('does not delay the employer response while the webhook is in flight', async () => {
    const db = createDb();
    const ctx = ctxCollector();
    let release;
    const blocked = new Promise(resolve => { release = resolve; });
    installFetch({
      webhook: async () => { await blocked; return new Response('ok', {status: 200}); },
    });
    const started = Date.now();
    const res = await Promise.race([
      postJob(envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}), ctx),
      new Promise((_, reject) => setTimeout(() => reject(new Error('submission waited on webhook')), 1000)),
    ]);
    assert.equal(res.status, 201);
    assert.ok(Date.now() - started < 1000);
    release();
    await ctx.flush();
  });

  it('still returns 201 when webhook delivery fails', async () => {
    const db = createDb();
    const ctx = ctxCollector();
    const logs = [];
    console.error = (...args) => { logs.push(args.map(String).join(' ')); };
    installFetch({
      webhook: async () => { throw new TypeError(`fetch failed ${WEBHOOK_URL} ${WEBHOOK_KEY}`); },
    });
    const res = await postJob(envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}), ctx);
    assert.equal(res.status, 201);
    await ctx.flush();
    assert.equal(db.posts.length, 1);
    const joined = logs.join('\n');
    assert.match(joined, /notify webhook failed/);
    assert.equal(joined.includes(WEBHOOK_URL), false);
    assert.equal(joined.includes(WEBHOOK_KEY), false);
  });

  it('retries once on a 5xx and on a network error', async () => {
    for (const first of ['http', 'network']) {
      const db = createDb();
      const ctx = ctxCollector();
      let n = 0;
      installFetch({
        webhook: async () => {
          n += 1;
          if (n === 1 && first === 'http') return new Response('no', {status: 503});
          if (n === 1 && first === 'network') throw new TypeError('network down');
          return new Response('ok', {status: 200});
        },
      });
      const res = await postJob(envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}), ctx);
      assert.equal(res.status, 201);
      await ctx.flush();
      assert.equal(n, 2, first);
    }
  });

  it('does not retry a 4xx webhook response', async () => {
    const db = createDb();
    const ctx = ctxCollector();
    let n = 0;
    console.error = () => {};
    installFetch({
      webhook: async () => { n += 1; return new Response('no', {status: 401}); },
    });
    const res = await postJob(envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}), ctx);
    assert.equal(res.status, 201);
    await ctx.flush();
    assert.equal(n, 1);
  });

  it('accepts bare, Bearer, and Authorization header key formats', async () => {
    const variants = [WEBHOOK_KEY, `Bearer ${WEBHOOK_KEY}`, `Authorization: Bearer ${WEBHOOK_KEY}`];
    for (const key of variants) {
      const db = createDb();
      const ctx = ctxCollector();
      const calls = installFetch({webhook: async () => new Response('ok', {status: 200})});
      const res = await postJob(envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: key}), ctx);
      assert.equal(res.status, 201);
      await ctx.flush();
      const hooks = webhookCalls(calls);
      assert.equal(hooks.length, 1, key);
      assert.equal(hooks[0].init.headers.Authorization, `Bearer ${WEBHOOK_KEY}`, key);
    }
  });

  it('skips silently when either secret is unset', async () => {
    for (const extra of [{}, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL}, {NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}]) {
      const db = createDb();
      const ctx = ctxCollector();
      const calls = installFetch({webhook: async () => new Response('ok', {status: 200})});
      const res = await postJob(envFor(db, extra), ctx);
      assert.equal(res.status, 201);
      await ctx.flush();
      assert.equal(webhookCalls(calls).length, 0);
    }
  });

  it('does not notify for rejected public submissions', async () => {
    const db = createDb();
    const ctx = ctxCollector();
    const calls = installFetch({
      turnstileOk: false,
      webhook: async () => new Response('ok', {status: 200}),
    });
    const invalid = await postJob(envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}), ctx, {...JOB, title: 'x'});
    assert.equal(invalid.status, 422);
    const denied = await postJob(envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}), ctx);
    assert.equal(denied.status, 403);
    await ctx.flush();
    assert.equal(db.posts.length, 0);
    assert.equal(webhookCalls(calls).length, 0);
  });

  it('does not notify for admin-created posts', async () => {
    const db = createDb();
    const ctx = ctxCollector();
    const calls = installFetch({webhook: async () => new Response('ok', {status: 200})});
    const req = await adminReq('/api/admin/jobs', {token: accessJwt(), body: JSON.stringify(JOB)});
    const res = await worker.fetch(req, envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY}), ctx);
    assert.equal(res.status, 201);
    await ctx.flush();
    assert.equal(db.posts.length, 1);
    assert.equal(webhookCalls(calls).length, 0);
  });

  it('requires Access for the admin webhook test and reports delivery', async () => {
    const db = createDb();
    const env = envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: `Authorization: Bearer ${WEBHOOK_KEY}`});
    const unauth = await worker.fetch(await adminReq('/api/admin/notify-test'), env, ctxCollector());
    assert.equal(unauth.status, 401);

    const calls = installFetch({webhook: async () => new Response('ok', {status: 200})});
    const getDenied = await worker.fetch(await adminReq('/api/admin/notify-test', {method: 'GET', token: accessJwt()}), env, ctxCollector());
    assert.equal(getDenied.status, 405);

    const ok = await worker.fetch(await adminReq('/api/admin/notify-test', {token: accessJwt()}), env, ctxCollector());
    assert.equal(ok.status, 200);
    const okBody = await ok.json();
    assert.equal(okBody.ok, true);
    assert.equal(okBody.delivered, true);
    const hooks = webhookCalls(calls);
    assert.equal(hooks.length, 1);
    assert.deepEqual(JSON.parse(hooks[0].init.body), {event: 'test'});
    assert.equal(hooks[0].init.headers.Authorization, `Bearer ${WEBHOOK_KEY}`);
    assert.equal(db.posts.length, 0);
  });

  it('reports a failed admin webhook test without creating a post', async () => {
    const db = createDb();
    console.error = () => {};
    installFetch({webhook: async () => new Response('no', {status: 500})});
    const env = envFor(db, {NOTIFY_WEBHOOK_URL: WEBHOOK_URL, NOTIFY_WEBHOOK_KEY: WEBHOOK_KEY});
    const res = await worker.fetch(await adminReq('/api/admin/notify-test', {token: accessJwt()}), env, ctxCollector());
    assert.equal(res.status, 502);
    const body = await res.json();
    assert.equal(body.ok, false);
    assert.equal(body.delivered, false);
    assert.equal(JSON.stringify(body).includes(WEBHOOK_URL), false);
    assert.equal(JSON.stringify(body).includes(WEBHOOK_KEY), false);
    assert.equal(db.posts.length, 0);
  });

  it('includes a Test webhook button on the admin page', async () => {
    installFetch();
    const req = new Request('https://jobs.kaamkotha.com/admin', {headers: {'cf-access-jwt-assertion': accessJwt()}});
    const res = await worker.fetch(req, envFor(createDb()), ctxCollector());
    assert.equal(res.status, 200);
    const html = await res.text();
    assert.match(html, /id="notify-test"/);
    assert.match(html, /Test webhook/);
  });
});
