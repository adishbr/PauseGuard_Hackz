import assert from 'node:assert/strict'
import { once } from 'node:events'
import { createServer, request } from 'node:http'
import { test } from 'node:test'
import { createMockApi } from '../mocks/payment-api.ts'
import { demoReviewDurationHeader, reviewDurations } from '../mocks/reviewPreference.ts'
import { demoAccountPath } from '../src/types/account.ts'
import { formatRupees, toPaise } from '../src/services/demoSession.ts'
import { isLocale, translator } from '../src/locales/messages.ts'
import { parsePayment } from '../src/services/paymentResponse.ts'
import { isLoopbackHost, isRealBackendMode } from '../src/services/backendMode.ts'
import { accountApi, AccountError, provisionedIdentityError } from '../src/services/accountApi.ts'
import { AdminApiError, razorpayApi, validateRazorpayTestKey } from '../src/services/adminApi.ts'

const demoTokens = { payer: 'payer', guardian: 'guardian' }
const coerced = { beneficiary_id: 'supplier_new', amount_paise: 5_500_000, purpose: 'kyc_verification', idempotency_key: 'attempt-1' }
const routine = { beneficiary_id: 'merchant_familiar', amount_paise: 10_000, purpose: 'purchase', idempotency_key: 'attempt-2' }

async function fixture(t) {
  let now = Date.parse('2026-11-09T10:00:00Z')
  const handler = createMockApi(() => now)
  const server = createServer((request, response) => handler(request, response, () => response.writeHead(404).end()))
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => new Promise((resolve) => server.close(resolve)))

  const origin = `http://127.0.0.1:${server.address().port}`
  async function account(path, body, token, method) {
    const response = await fetch(origin + demoAccountPath + path, {
      method: method ?? (body ? 'POST' : 'GET'),
      headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    })
    return { code: response.status, body: await response.json() }
  }
  const tokens = new Map()
  for (const role of ['payer', 'guardian']) {
    tokens.set(role, (await account('/session', { role, sample: true })).body.token)
  }
  tokens.set('pauseguard-demo-unassigned-guardian', (await account('/register', {
    role: 'guardian', name: 'Other Demo', contact: 'other@fixture.test',
  })).body.token)
  async function call(path, token, body, headers = {}) {
    const response = await fetch(`http://127.0.0.1:${server.address().port}/api/v2${path}`, {
      method: body ? 'POST' : 'GET',
      headers: { Authorization: `Bearer ${tokens.get(token) ?? token}`, 'Content-Type': 'application/json', ...headers },
      body: body ? JSON.stringify(body) : undefined,
    })
    return { code: response.status, body: await response.json(), duration: response.headers.get(demoReviewDurationHeader) }
  }

  return {
    call, account, origin,
    create: async (input) => (await call('/payments', demoTokens.payer, input)).body,
    advance: (ms) => { now += ms },
  }
}

test('amounts convert to integer paise without accepting invalid or unsafe inputs', () => {
  assert.equal(toPaise('100.01'), 10_001)
  assert.equal(toPaise(' 1.2 '), 120)
  assert.equal(toPaise('90071992547409.91'), Number.MAX_SAFE_INTEGER)
  assert.equal(formatRupees(5_500_005), '₹55,000.05')
  assert.equal(formatRupees(Number.MAX_SAFE_INTEGER), '₹9,00,71,99,25,47,409.91')
  for (const value of ['', '0', '-1', '1e3', '1.005', '1,000', '90071992547409.92']) {
    assert.equal(toPaise(value), null)
  }
})

test('guardian reads and decisions expose only the V2 redacted fields', async (t) => {
  const { call, create } = await fixture(t)
  const payment = await create({ ...coerced, role: 'guardian', guardian_id: 'demo-other' })
  assert.equal(payment.status, 'AWAITING_GUARDIAN')
  assert.equal(payment.amount_paise, 5_500_000)
  assert.equal(payment.guardian_deadline, '2026-11-09T10:00:30.000Z')
  const route = `/payments/${payment.id}`
  const fields = ['guardian_deadline', 'id', 'message', 'status', 'tier']
  const view = await call(route, demoTokens.guardian)
  assert.equal(view.code, 200)
  assert.deepEqual(Object.keys(view.body).sort(), fields)
  const unassigned = await call(route, 'pauseguard-demo-unassigned-guardian')
  assert.equal(unassigned.code, 404)
  assert.deepEqual(Object.keys(unassigned.body), ['detail'])
  assert.equal((await call(route, 'invalid')).code, 401)
  assert.equal((await call('/payments', demoTokens.guardian, coerced)).code, 403)
  assert.equal((await call(`${route}/guardian/decision`, demoTokens.payer, { decision: 'approve' })).code, 403)
  assert.equal((await call(`${route}/confirm`, demoTokens.guardian, { idempotency_key: 'fake' })).code, 403)
  const rejection = await call(`${route}/guardian/decision`, demoTokens.guardian, { decision: 'reject' })
  assert.equal(rejection.code, 200)
  assert.deepEqual(Object.keys(rejection.body).sort(), fields)
  assert.equal(rejection.body.status, 'REJECTED')
  assert.equal((await call(`${route}/guardian/decision`, demoTokens.guardian, { decision: 'approve' })).code, 409)
  assert.equal((await call(`${route}/confirm`, demoTokens.payer, { idempotency_key: 'fake' })).code, 409)
})

test('guardian approval requires separate payer confirmation and duplicate retries execute once', async (t) => {
  const { call, create } = await fixture(t)
  const [payment, duplicate] = await Promise.all([create(coerced), create(coerced)])
  assert.equal(duplicate.id, payment.id)
  assert.equal((await call('/payments', demoTokens.payer, { ...coerced, amount_paise: 123 })).code, 409)
  const route = `/payments/${payment.id}`
  const approval = await call(`${route}/guardian/decision`, demoTokens.guardian, { decision: 'approve' })
  assert.equal(approval.body.status, 'READY_TO_EXECUTE')
  const key = { idempotency_key: 'same-confirmation' }
  const results = await Promise.all([
    call(`${route}/confirm`, demoTokens.payer, key),
    call(`${route}/confirm`, demoTokens.payer, key),
  ])
  assert.equal(results[0].code, 200)
  assert.equal(results[0].body.status, 'EXECUTED')
  assert.equal(results[0].body.version, 3)
  assert.deepEqual(results[0], results[1])
  assert.equal((await call(`${route}/confirm`, demoTokens.payer, { idempotency_key: 'different' })).code, 409)
  assert.equal((await call(`${route}/cancel`, demoTokens.payer, {})).code, 409)
})

for (const seconds of reviewDurations) {
  test(`the ${seconds}-second fixture deadline survives retries and expires without executing`, async (t) => {
    const { call, advance } = await fixture(t)
    const headers = { [demoReviewDurationHeader]: String(seconds) }
    const created = await call('/payments', demoTokens.payer, coerced, headers)
    assert.equal(created.code, 200)
    assert.equal(created.duration, String(seconds))
    const payment = created.body
    const deadline = new Date(Date.parse('2026-11-09T10:00:00Z') + seconds * 1_000).toISOString()
    assert.equal(payment.guardian_deadline, deadline)
    const route = `/payments/${payment.id}`
    const guardian = await call(route, demoTokens.guardian)
    assert.equal(guardian.body.guardian_deadline, deadline)
    assert.equal(guardian.duration, String(seconds))
    assert.equal((await call(route, 'pauseguard-demo-unassigned-guardian')).duration, null)

    advance(seconds * 1_000 - 1)
    const duplicate = await call('/payments', demoTokens.payer, coerced, {
      [demoReviewDurationHeader]: String(seconds === 30 ? 60 : 30),
    })
    assert.deepEqual(duplicate, created)
    assert.equal((await call(`${route}/fallback/activate`, demoTokens.payer, {})).code, 409)
    advance(1)
    assert.equal((await call(`${route}/guardian/decision`, demoTokens.guardian, { decision: 'approve' })).code, 409)
    const fallback = await call(route, demoTokens.payer)
    assert.equal(fallback.body.status, 'AWAITING_FALLBACK_REVIEW')
    assert.equal(fallback.body.version, payment.version + 1)
    assert.equal(fallback.duration, null)
    assert.equal((await call(`${route}/confirm`, demoTokens.payer, { idempotency_key: 'late' })).code, 409)
    assert.equal((await call(`${route}/cancel`, demoTokens.payer, {})).body.status, 'CANCELLED')
  })
}

test('the fixture validates duration hints and skips review for routine payments', async (t) => {
  const { call } = await fixture(t)
  const headers = (value) => ({ [demoReviewDurationHeader]: value })
  assert.equal((await call('/payments', demoTokens.payer, coerced, headers('90'))).code, 422)
  assert.equal((await call('/payments', demoTokens.payer, coerced, headers('30, 60'))).code, 422)
  const result = await call('/payments', demoTokens.payer, routine, headers('60'))
  assert.equal(result.body.status, 'READY_TO_EXECUTE')
  assert.equal(result.body.guardian_deadline, null)
  assert.equal(result.duration, null)
})

test('routine and warning flows do not alert a guardian, and a flagged fixture is rejected', async (t) => {
  const { call, create } = await fixture(t)
  const normal = await create(routine)
  assert.equal(normal.status, 'READY_TO_EXECUTE')
  assert.equal((await call(`/payments/${normal.id}`, demoTokens.guardian)).code, 404)

  const warning = await create({ ...coerced, purpose: 'supplier_payment' })
  const warningPath = `/payments/${warning.id}`
  assert.equal(warning.status, 'AWAITING_WARNING')
  assert.equal((await call(warningPath, demoTokens.guardian)).code, 404)
  assert.equal((await call(`${warningPath}/confirm`, demoTokens.payer, { idempotency_key: 'early' })).code, 409)
  assert.equal((await call(`${warningPath}/warning/acknowledge`, demoTokens.payer, {})).body.status, 'READY_TO_EXECUTE')
  assert.equal((await call(`${warningPath}/cancel`, demoTokens.payer, {})).body.status, 'CANCELLED')

  const blocked = await create({ ...routine, idempotency_key: 'flagged', beneficiary_id: 'recipient_flagged' })
  assert.equal(blocked.status, 'REJECTED')
  assert.equal((await call(`/payments/${blocked.id}/confirm`, demoTokens.payer, { idempotency_key: 'blocked' })).code, 409)
})

test('payer cancellation racing a guardian rejection keeps the terminal decision', async (t) => {
  const { call, create } = await fixture(t)
  const { id } = await create(coerced)
  const route = `/payments/${id}`
  const results = await Promise.all([
    call(`${route}/cancel`, demoTokens.payer, {}),
    call(`${route}/guardian/decision`, demoTokens.guardian, { decision: 'reject' }),
  ])
  assert.deepEqual(results.map(({ code }) => code).sort(), [200, 409])
  const winner = results.find(({ code }) => code === 200).body.status
  assert.ok(['CANCELLED', 'REJECTED'].includes(winner))
  assert.equal((await call(route, demoTokens.payer)).body.status, winner)
})

test('payment response validation fails closed for wrong references, malformed data and leaked guardian fields', () => {
  const id = 'pg_test'
  const guardian = { id, status: 'AWAITING_GUARDIAN', tier: 3, guardian_deadline: '2026-11-09T10:00:30Z', message: 'Review.' }
  const payer = { ...guardian, amount_paise: 10_005, beneficiary_id: 'merchant_familiar', purpose: 'purchase',
    version: 1, reason_codes: [], risk_score: 5 }

  assert.deepEqual(parsePayment(guardian, 'guardian', id), guardian)
  assert.equal(parsePayment(payer, 'payer', id).amount_paise, 10_005)
  assert.equal(parsePayment({ ...guardian, amount_paise: 10_005 }, 'guardian', id), undefined)
  assert.equal(parsePayment({ ...guardian, guardian_deadline: null }, 'guardian', id), undefined)
  assert.equal(parsePayment({ ...guardian, guardian_deadline: 'invalid' }, 'guardian', id), undefined)
  assert.equal(parsePayment({ ...guardian, status: 'PENDING_REVIEW' }, 'guardian', id), undefined)
  assert.equal(parsePayment({ ...guardian, tier: 4 }, 'guardian', id), undefined)
  assert.equal(parsePayment({ ...payer, amount_paise: '10005' }, 'payer', id), undefined)
  assert.equal(parsePayment({ ...payer, status: 'EXECUTED', version: '1' }, 'payer', id), undefined)
  assert.equal(parsePayment(guardian, 'guardian', 'pg_other'), undefined)
})

test('local-language input keeps exact paise and locale switches keep canonical payment keys', () => {
  for (const input of ['१००.०५', '౧౦౦.౦౫', '೧೦೦.೦೫']) assert.equal(toPaise(input), 10_005)
  assert.equal(toPaise('೧೦೦.೦೫೫'), null)
  for (const locale of ['kn', 'hi', 'te']) {
    assert.equal(isLocale(locale), true)
    assert.notEqual(translator(locale)('confirm'), translator('en')('confirm'))
    assert.notEqual(translator(locale)('fallbackDetail'), translator('en')('fallbackDetail'))
  }
  assert.equal(isLocale('unknown'), false)
})

test('the fixture rejects whitespace idempotency keys and leaves timeout decisions closed', async (t) => {
  const { call, create, advance } = await fixture(t)
  assert.equal((await call('/payments', demoTokens.payer, { ...coerced, idempotency_key: ' ' })).code, 422)
  const payment = await create(coerced)
  const route = `/payments/${payment.id}`
  advance(30_000)
  const [lateApproval, lateRejection, fallback] = await Promise.all([
    call(`${route}/guardian/decision`, demoTokens.guardian, { decision: 'approve' }),
    call(`${route}/guardian/decision`, demoTokens.guardian, { decision: 'reject' }),
    call(`${route}/fallback/activate`, demoTokens.payer, {}),
  ])
  assert.equal(lateApproval.code, 409)
  assert.equal(lateRejection.code, 409)
  assert.equal(fallback.body.status, 'AWAITING_FALLBACK_REVIEW')
  assert.equal((await call(route, demoTokens.payer)).body.version, payment.version + 1)
})

test('demo onboarding isolates roles, validates fictional details and expires sessions', async (t) => {
  const { account, call, advance } = await fixture(t)
  const payer = { role: 'payer', name: 'New Demo', contact: 'new@fixture.test', category: 'enterprise', language: 'kn' }
  assert.equal((await account('/register', { ...payer, contact: 'not-an-email' })).code, 422)
  assert.equal((await account('/register', { ...payer, contact: '12345' })).code, 422)
  assert.equal((await account('/register', { ...payer, contact: '+1234567890' })).code, 422)
  const gmailPayer = await account('/register', { ...payer, name: 'Gmail User', contact: 'new@gmail.com' })
  assert.equal(gmailPayer.code, 200)
  assert.equal((await account('/session', { role: 'payer', contact: 'new@gmail.com' })).code, 200)
  const mobilePayer = await account('/register', { ...payer, name: 'Mobile User', contact: '9876543210' })
  assert.equal(mobilePayer.code, 200)
  assert.equal((await account('/session', { role: 'payer', contact: '+919876543210' })).code, 200)
  assert.equal((await account('/register', { ...payer, name: 'Duplicate User', contact: '+919876543210' })).code, 409)
  assert.equal((await account('/register', { ...payer, role: 'admin' })).code, 422)
  const registered = await account('/register', payer)
  assert.equal(registered.code, 200)
  assert.equal(registered.body.profile.category, 'enterprise')
  assert.equal(registered.body.profile.language, 'kn')
  const token = registered.body.token
  assert.equal((await account('/register', payer)).code, 409)
  assert.equal((await account('/session', { contact: payer.contact, role: 'guardian' })).code, 404)
  assert.equal((await account('/profile', { quietStart: '22:00' }, token)).code, 422)
  const updated = await account('/profile', { largeText: true, quietStart: '22:00', quietEnd: '06:00',
    callConsent: true, thresholdPaise: 100, role: 'guardian', sample: true }, token)
  assert.equal(updated.body.role, 'payer')
  assert.equal(updated.body.sample, false)
  assert.equal(updated.body.callConsent, true)
  assert.equal((await account('/session', undefined, token)).body.profile.largeText, true)
  const ready = (await call('/payments', token, routine)).body
  assert.equal(ready.status, 'READY_TO_EXECUTE')
  assert.ok(ready.reason_codes.includes('RC_CUSTOMER_ALERT_PREFERENCE'))
  assert.equal((await call('/payments', token, { ...routine, idempotency_key: 'flagged', beneficiary_id: 'recipient_flagged' })).body.status, 'REJECTED')
  assert.equal((await account('/profile', { safeLock: true }, token)).body.safeLock, true)
  assert.equal((await call(`/payments/${ready.id}/confirm`, token, { idempotency_key: 'lock' })).body.status, 'REJECTED')
  assert.equal((await call('/payments', token, { ...routine, idempotency_key: 'new-locked' })).body.status, 'REJECTED')
  assert.equal((await account('/session', undefined, token, 'DELETE')).code, 200)
  assert.equal((await call('/payments', token, routine)).code, 401)
  const next = await account('/session', { role: 'payer', contact: payer.contact })
  assert.equal(next.code, 200)
  advance(30 * 60_000)
  assert.equal((await account('/session', undefined, next.body.token)).code, 401)
  assert.equal((await call('/payments', 'pauseguard-demo-payer', routine)).code, 401)
})

test('enrollment consent gates reviews and revocation invalidates a previously approved payment', async (t) => {
  const { account, call } = await fixture(t)
  const payer = (await account('/register', { role: 'payer', name: 'Invite Demo', contact: 'payer@enrollment.test' })).body.token
  const guardian = (await account('/register', { role: 'guardian', name: 'Review Demo', contact: '0000012345' })).body.token
  const unrelated = (await account('/register', { role: 'guardian', name: 'Other Guardian', contact: 'other@enrollment.test' })).body.token
  const request = { action: 'invite', name: 'Review Demo', contact: '0000012345', relationship: 'Family' }
  assert.equal((await account('/enrollment', request, payer)).code, 422)
  assert.equal((await account('/enrollment', { ...request, contact: 'ravi@pauseguard.test', consent: true }, payer)).code, 422)
  assert.equal((await account('/enrollment', { ...request, consent: true }, guardian)).code, 403)
  const pending = (await account('/enrollment', { ...request, consent: true }, payer)).body[0]
  assert.equal(pending.status, 'Pending')
  assert.deepEqual((await account('/enrollment', undefined, unrelated)).body, [])
  assert.equal((await account('/enrollment', { action: 'accept', id: pending.id, consent: true }, unrelated)).code, 404)
  assert.equal((await account('/enrollment', { action: 'accept', id: pending.id }, guardian)).code, 422)
  assert.equal((await call('/payments', payer, { ...coerced, idempotency_key: 'pending' })).body.status, 'AWAITING_FALLBACK_REVIEW')
  assert.equal((await account('/enrollment', { action: 'decline', id: pending.id }, guardian)).body[0].status, 'Declined')
  const next = (await account('/enrollment', { ...request, consent: true }, payer)).body[0]
  assert.equal((await account('/enrollment', { action: 'accept', id: next.id, consent: true }, guardian)).body[0].status, 'Accepted')
  const payment = (await call('/payments', payer, coerced, { [demoReviewDurationHeader]: '60' })).body
  assert.equal(payment.status, 'AWAITING_GUARDIAN')
  assert.equal((await account('/reviews', undefined, guardian)).body.id, payment.id)
  const route = `/payments/${payment.id}`
  assert.equal((await call(route, unrelated)).code, 404)
  assert.deepEqual(Object.keys((await call(route, guardian)).body).sort(), ['guardian_deadline', 'id', 'message', 'status', 'tier'])
  assert.equal((await call(route + '/guardian/decision', guardian, { decision: 'approve' })).body.status, 'READY_TO_EXECUTE')
  assert.equal((await account('/enrollment', { action: 'withdraw', id: next.id }, guardian)).body[0].status, 'Revoked')
  assert.equal((await call(route, guardian)).code, 404)
  assert.equal((await call(route + '/confirm', payer, { idempotency_key: 'after-revoke' })).body.status, 'REJECTED')
})


test('demo enrollment and registration decode Unicode names split across chunks', async (t) => {
  const server = createServer(createMockApi())
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(() => new Promise((resolve) => server.close(resolve)))
  const name = 'ಆಶಾ ಡೆಮೊ'
  const payload = Buffer.from(JSON.stringify({ role: 'payer', name, contact: 'unicode@fixture.test' }))
  const cut = payload.indexOf(Buffer.from(name)) + 1
  const result = await new Promise((resolve, reject) => {
    const connection = request({
      host: '127.0.0.1', port: server.address().port, path: demoAccountPath + '/register',
      method: 'POST', headers: { 'Content-Type': 'application/json' },
    }, (response) => {
      let body = ''
      response.setEncoding('utf8')
      response.on('data', (chunk) => { body += chunk })
      response.on('end', () => resolve({ code: response.statusCode, body: JSON.parse(body) }))
      response.on('error', reject)
    })
    connection.on('error', reject)
    connection.write(payload.subarray(0, cut))
    setTimeout(() => connection.end(payload.subarray(cut)), 20)
  })
  assert.equal(result.code, 200)
  assert.equal(result.body.profile.name, name)
})

test('realistic authentication and onboarding: standard emails, Indian mobiles, and role isolation', async (t) => {
  const { account } = await fixture(t)

  // 1. Valid standard email domains (Gmail, Outlook, Yahoo)
  const gmailReg = await account('/register', {
    role: 'payer', name: 'Asha Verma', contact: 'asha.verma@gmail.com', category: 'personal', language: 'en',
  })
  assert.equal(gmailReg.code, 200)
  assert.equal(gmailReg.body.profile.contact, 'asha.verma@gmail.com')

  const outlookReg = await account('/register', {
    role: 'payer', name: 'Rohan Mehta', contact: 'rohan.m@outlook.com', category: 'professional', language: 'kn',
  })
  assert.equal(outlookReg.code, 200)

  const yahooReg = await account('/register', {
    role: 'guardian', name: 'Kavita Rao', contact: 'kavita_rao@yahoo.com', language: 'te',
  })
  assert.equal(yahooReg.code, 200)

  // 2. Valid Indian mobile numbers and cross-prefix login (+91 vs 10-digit)
  const mobileReg = await account('/register', {
    role: 'payer', name: 'Vikram Singh', contact: '9876543210', category: 'small_business', language: 'hi',
  })
  assert.equal(mobileReg.code, 200)
  assert.equal(mobileReg.body.profile.contact, '9876543210')

  // Sign in with +91 prefix for the 10-digit registered number
  const prefixLogin = await account('/session', { role: 'payer', contact: '+919876543210' })
  assert.equal(prefixLogin.code, 200)
  assert.equal(prefixLogin.body.profile.name, 'Vikram Singh')

  // Register with +91 prefix and sign in with bare 10-digit
  const plus91Reg = await account('/register', {
    role: 'guardian', name: 'Sunil Kumar', contact: '+919123456789', language: 'en',
  })
  assert.equal(plus91Reg.code, 200)
  const bareLogin = await account('/session', { role: 'guardian', contact: '9123456789' })
  assert.equal(bareLogin.code, 200)
  assert.equal(bareLogin.body.profile.name, 'Sunil Kumar')

  // 3. Duplicate contact detection across formats (409 Conflict)
  assert.equal((await account('/register', {
    role: 'payer', name: 'Imposter Vikram', contact: '+919876543210',
  })).code, 409)

  assert.equal((await account('/register', {
    role: 'guardian', name: 'Duplicate Asha', contact: 'asha.verma@gmail.com',
  })).code, 409)

  // 4. Input validation (422 Unprocessable)
  const invalidContacts = [
    'plainaddress',
    'missingatsign.com',
    '@nodomain.com',
    'username@.com',
    '12345',              // Too short
    '+1234567890123',     // Non-Indian country code
    '5876543210',         // Invalid Indian mobile start digit (must be 6-9)
    '987654321',          // 9 digits (too short)
    '98765432100',        // 11 digits (too long)
  ]
  for (const badContact of invalidContacts) {
    const res = await account('/register', { role: 'payer', name: 'Test User', contact: badContact })
    assert.equal(res.code, 422, `Expected 422 for contact: ${badContact}`)
  }

  // 5. Role isolation: Payer cannot login as Guardian, Guardian cannot login as Payer
  assert.equal((await account('/session', { role: 'guardian', contact: 'asha.verma@gmail.com' })).code, 404)
  assert.equal((await account('/session', { role: 'payer', contact: 'kavita_rao@yahoo.com' })).code, 404)

  // 6. Realistic Guardian Invitation and Acceptance Flow
  const payerToken = gmailReg.body.token
  const guardianContact = 'guardian.safety@gmail.com'

  // Payer invites realistic guardian
  const inviteRes = await account('/enrollment', {
    action: 'invite', name: 'Safety Guardian', contact: guardianContact, relationship: 'Family', consent: true,
  }, payerToken)
  assert.equal(inviteRes.code, 200)
  assert.equal(inviteRes.body[0].status, 'Pending')
  const inviteId = inviteRes.body[0].id

  // Guardian registers and accepts
  const guardianSession = (await account('/register', {
    role: 'guardian', name: 'Safety Guardian', contact: guardianContact,
  })).body
  const pendingForGuardian = await account('/enrollment', undefined, guardianSession.token)
  assert.equal(pendingForGuardian.code, 200)
  assert.equal(pendingForGuardian.body.length, 1)
  assert.equal(pendingForGuardian.body[0].id, inviteId)

  // Accept with explicit consent
  const acceptRes = await account('/enrollment', {
    action: 'accept', id: inviteId, consent: true,
  }, guardianSession.token)
  assert.equal(acceptRes.code, 200)
  assert.equal(acceptRes.body[0].status, 'Accepted')

  // Payer checks status
  const payerCheck = await account('/enrollment', undefined, payerToken)
  assert.equal(payerCheck.body[0].status, 'Accepted')

  // Payer revokes
  const revokeRes = await account('/enrollment', { action: 'revoke', id: inviteId }, payerToken)
  assert.equal(revokeRes.code, 200)
  assert.equal(revokeRes.body[0].status, 'Revoked')
})

test('admin login, role isolation, synthetic payer context and hash-chained audit verification', async (t) => {
  const { account, call, create } = await fixture(t)

  // 1. Public admin self-registration is blocked; unprovisioned admin login returns 404
  assert.equal((await account('/register', { role: 'admin', name: 'Fake Admin', contact: 'fake@admin.test' })).code, 422)
  assert.equal((await account('/session', { role: 'admin', contact: 'unknown@admin.test' })).code, 404)

  // 2. Provisioned demo admin login succeeds
  const adminLogin = await account('/session', { role: 'admin', contact: 'admin@pauseguard.test' })
  assert.equal(adminLogin.code, 200)
  assert.equal(adminLogin.body.profile.role, 'admin')
  const adminToken = adminLogin.body.token

  const sampleAdmin = await account('/session', { role: 'admin', sample: true })
  assert.equal(sampleAdmin.code, 200)
  assert.equal(sampleAdmin.body.profile.id, 'demo-admin')

  // 3. Normal payer and guardian cannot access admin endpoints
  const realPayerToken = (await account('/session', { role: 'payer', sample: true })).body.token
  const realGuardianToken = (await account('/session', { role: 'guardian', sample: true })).body.token
  assert.equal((await account('/admin/test-payer', {}, realPayerToken)).code, 403)
  assert.equal((await account('/admin/test-payer', {}, realGuardianToken)).code, 403)
  assert.equal((await account('/admin/audit', undefined, realPayerToken)).code, 403)
  assert.equal((await call('/audit/verify', demoTokens.payer)).code, 403)
  assert.equal((await call('/audit/verify', demoTokens.guardian)).code, 403)

  // 4. Admin cannot call payer endpoints directly or access another payer's payment
  const realPayerPayment = await create(routine)
  assert.equal((await call('/payments', adminToken, routine)).code, 403)
  assert.equal((await call(`/payments/${realPayerPayment.id}`, adminToken)).code, 404)
  assert.equal((await account('/enrollment', undefined, adminToken)).code, 403)

  // 5. Admin obtains an explicitly authorized synthetic payer context & runs test payments
  const synthRes = await account('/admin/test-payer', { safeLock: false }, adminToken)
  assert.equal(synthRes.code, 200)
  assert.equal(synthRes.body.profile.id, 'admin-synthetic-payer')
  assert.equal(synthRes.body.profile.role, 'payer')
  const synthToken = synthRes.body.token

  // Coerced KYC without guardian goes to AWAITING_FALLBACK_REVIEW (never bypasses)
  const fallbackTest = await call('/payments', synthToken, { ...coerced, idempotency_key: 'admin-coerced-1' })
  assert.equal(fallbackTest.code, 200)
  assert.equal(fallbackTest.body.status, 'AWAITING_FALLBACK_REVIEW')
  assert.equal(fallbackTest.body.tier, 3)

  // Routine test reaches READY_TO_EXECUTE and executes only after separate confirmation
  const routineTest = await call('/payments', synthToken, { ...routine, idempotency_key: 'admin-routine-1' })
  assert.equal(routineTest.code, 200)
  assert.equal(routineTest.body.status, 'READY_TO_EXECUTE')
  const confirmed = await call(`/payments/${routineTest.body.id}/confirm`, synthToken, { idempotency_key: 'admin-confirm-1' })
  assert.equal(confirmed.code, 200)
  assert.equal(confirmed.body.status, 'EXECUTED')

  // Safe-Lock toggle on synthetic payer blocks subsequent tests
  const lockedCtx = await account('/admin/test-payer', { safeLock: true }, adminToken)
  assert.equal(lockedCtx.code, 200)
  assert.equal(lockedCtx.body.profile.safeLock, true)
  const blockedBySafeLock = await call('/payments', lockedCtx.body.token, { ...routine, idempotency_key: 'admin-safelock-1' })
  assert.equal(blockedBySafeLock.code, 200)
  assert.equal(blockedBySafeLock.body.status, 'REJECTED')

  // 6. Admin audit is isolated to synthetic payer only & hash chain verifies
  const auditRes = await account('/admin/audit', undefined, adminToken)
  assert.equal(auditRes.code, 200)
  const auditPaymentIds = auditRes.body.payments.map((p) => p.id)
  assert.ok(auditPaymentIds.includes(routineTest.body.id))
  assert.ok(!auditPaymentIds.includes(realPayerPayment.id))
  assert.ok(auditRes.body.events.length >= 4)

  const verifyRes = await call('/audit/verify', adminToken)
  assert.equal(verifyRes.code, 200)
  assert.equal(verifyRes.body.valid, true)
  assert.ok(verifyRes.body.total_events >= 4)
})

test('Razorpay Test Mode merchant sandbox isolation, idempotency, key validation, and admin verification', async (t) => {
  const { call, account, origin } = await fixture(t)

  // 0. Live key validation guard must always reject rzp_live_* and malformed keys
  assert.equal(validateRazorpayTestKey('rzp_test_valid123'), 'rzp_test_valid123')
  assert.throws(() => validateRazorpayTestKey('rzp_live_forbidden'), AdminApiError)
  assert.throws(() => validateRazorpayTestKey(''), AdminApiError)
  assert.throws(() => validateRazorpayTestKey('rzp_test_'), AdminApiError)

  // 1. Obtain admin session
  const adminRes = await account('/session', { role: 'admin', sample: true })
  assert.equal(adminRes.code, 200)
  const adminToken = adminRes.body.token

  // 2. Non-admin roles (payer, guardian) cannot call Razorpay sandbox endpoints (403)
  const payerOrder = await call('/sandbox/razorpay/orders', 'payer', { amount_paise: 50_000 })
  assert.equal(payerOrder.code, 403)

  const guardianOrder = await call('/sandbox/razorpay/orders', 'guardian', { amount_paise: 50_000 })
  assert.equal(guardianOrder.code, 403)

  const payerConfig = await call('/sandbox/razorpay/config', 'payer')
  assert.equal(payerConfig.code, 403)

  // 3. Admin can inspect config via razorpayApi (public test key only, no hardcoded secret)
  const config = await razorpayApi.getConfig(adminToken, origin)
  assert.equal(config.enabled, true)
  assert.equal(config.mode, 'test')
  assert.ok(config.key_id.startsWith('rzp_test_'))
  assert.equal('key_secret' in config, false)

  // 4. Admin creates an isolated merchant test order with idempotency
  const idemKey = 'idem-test-order-1'
  const orderRes = await razorpayApi.createOrder(
    adminToken,
    250_000,
    { receipt: 'rcpt_unit_01', notes: { purpose: 'merchant_checkout_test' }, idempotencyKey: idemKey },
    origin,
  )
  assert.ok(orderRes.id.startsWith('rzp_ord_'))
  assert.ok(orderRes.razorpay_order_id.startsWith('order_'))
  assert.equal(orderRes.amount_paise, 250_000)
  assert.equal(orderRes.status, 'created')
  assert.ok(orderRes.key_id.startsWith('rzp_test_'))

  // Reusing same idempotency key with same payload returns cached order
  const replayOrder = await razorpayApi.createOrder(
    adminToken,
    250_000,
    { receipt: 'rcpt_unit_01', notes: { purpose: 'merchant_checkout_test' }, idempotencyKey: idemKey },
    origin,
  )
  assert.equal(replayOrder.razorpay_order_id, orderRes.razorpay_order_id)

  // Reusing same idempotency key with conflicting amount fails with 409
  await assert.rejects(
    () =>
      razorpayApi.createOrder(
        adminToken,
        300_000,
        { receipt: 'rcpt_unit_01', notes: { purpose: 'merchant_checkout_test' }, idempotencyKey: idemKey },
        origin,
      ),
    (err) => err instanceof AccountError && err.status === 409,
  )

  // 5. Invalid signature fails closed with 400 and never marks order verified
  const badVerify = await call('/sandbox/razorpay/verify', adminToken, {
    razorpay_order_id: orderRes.razorpay_order_id,
    razorpay_payment_id: 'pay_test_1234567890',
    razorpay_signature: '0'.repeat(64),
  })
  assert.equal(badVerify.code, 400)

  // 6. Admin verifies valid checkout signature via backend
  const verifyRes = await razorpayApi.verifyPayment(
    adminToken,
    {
      razorpay_order_id: orderRes.razorpay_order_id,
      razorpay_payment_id: 'pay_test_1234567890',
      razorpay_signature: 'a'.repeat(64),
    },
    origin,
  )
  assert.equal(verifyRes.verified, true)
  assert.equal(verifyRes.reconciled_with_provider, true)
  assert.equal(verifyRes.status, 'paid')
  assert.equal(verifyRes.razorpay_order_id, orderRes.razorpay_order_id)

  // 7. Admin inspects persisted order status & payment history
  const statusRes = await razorpayApi.getOrderStatus(adminToken, orderRes.razorpay_order_id, origin)
  assert.equal(statusRes.razorpay_order_id, orderRes.razorpay_order_id)
  assert.equal(statusRes.status, 'paid')
  assert.equal(statusRes.payments.length, 1)
  assert.equal(statusRes.payments[0].id, 'pay_test_1234567890')
})

test('parsePayment accepts FastAPI FullPaymentView without risk_score/reason_codes and rejects invalid types', () => {
  const fastApiPayload = {
    id: 'pg_fast_1',
    status: 'AWAITING_GUARDIAN',
    amount_paise: 550000,
    tier: 3,
    beneficiary_id: 'supplier_new',
    purpose: 'kyc_verification',
    guardian_deadline: '2026-11-13T10:00:30Z',
    version: 1,
  }
  const parsed = parsePayment(fastApiPayload, 'payer')
  assert.ok(parsed)
  assert.equal(parsed.id, 'pg_fast_1')
  assert.equal(parsed.risk_score, 0)
  assert.deepEqual(parsed.reason_codes, [])

  assert.equal(parsePayment({ ...fastApiPayload, risk_score: 'high' }, 'payer'), undefined)
  assert.equal(parsePayment({ ...fastApiPayload, reason_codes: 'not-an-array' }, 'payer'), undefined)
})

test('backendMode helpers identify loopback hosts and default safely to mock mode', (t) => {
  const originalWindow = globalThis.window
  t.after(() => {
    globalThis.window = originalWindow
  })

  assert.equal(isRealBackendMode(), false)
  for (const hostname of ['127.0.0.1', 'localhost', '::1', '[::1]']) {
    globalThis.window = { location: { hostname } }
    assert.equal(isLoopbackHost(), true)
  }
  globalThis.window = { location: { hostname: 'pauseguard.pages.dev' } }
  assert.equal(isLoopbackHost(), false)
})

test('accountApi reports clear diagnostic when static host returns HTML 404 for /__pauseguard/demo', async (t) => {
  const originalFetch = globalThis.fetch
  const originalWindow = globalThis.window
  t.after(() => {
    globalThis.fetch = originalFetch
    globalThis.window = originalWindow
  })

  globalThis.window = {
    location: { hostname: 'pauseguard.pages.dev' },
    dispatchEvent: () => true,
  }
  globalThis.fetch = async () =>
    new Response('<!doctype html><html><body>Not Found</body></html>', {
      status: 404,
      headers: { 'Content-Type': 'text/html' },
    })

  await assert.rejects(
    () => accountApi.login('payer', '', true),
    (error) =>
      error instanceof AccountError &&
      error.status === 404 &&
      error.message.includes('The local demo server (/__pauseguard/demo) is not available on this host'),
  )
})

test('provisionedIdentityError explains server-enforced synthetic contacts per role', () => {
  const payerErr = provisionedIdentityError('payer', 'test@gmail.com')
  assert.equal(payerErr.status, 404)
  assert.match(payerErr.message, /asha@pauseguard\.test/)
  assert.match(payerErr.message, /Open sample payer/)

  const guardianErr = provisionedIdentityError('guardian', 'bhgjbd')
  assert.equal(guardianErr.status, 404)
  assert.match(guardianErr.message, /ravi@pauseguard\.test/)
  assert.match(guardianErr.message, /Open sample guardian/)

  const adminErr = provisionedIdentityError('admin', 'admin@gmail.com')
  assert.equal(adminErr.status, 404)
  assert.match(adminErr.message, /admin@pauseguard\.test/)
  assert.match(adminErr.message, /Open sample admin/)
})

test('V5 accountApi methods route to /api/v2/auth, /api/v2/identity, and /api/v2/guardian/invitations cleanly', async () => {
  const calls = []
  const origFetch = globalThis.fetch
  globalThis.fetch = async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method ?? 'GET', headers: init.headers, body: init.body })
    const u = String(url)
    const jsonHeaders = { 'content-type': 'application/json' }
    if (u.endsWith('/api/v2/auth/signup')) {
      return new Response(JSON.stringify({
        user_id: 'u1', email: 'v5payer@example.com', full_name: 'Asha V5', role: 'payer',
        verification_status: 'PENDING', challenge_id: 'ch_1', dev_otp_preview: '123456',
      }), { status: 201, headers: jsonHeaders })
    }
    if (u.endsWith('/api/v2/auth/login')) {
      return new Response(JSON.stringify({
        access_token: 'pg_v5_tok_123', user_id: 'u1', role: 'payer', email: 'v5payer@example.com',
        full_name: 'Asha V5', expires_at: '2026-11-15T00:00:00Z', email_verified: true, assurance_level: 'UNVERIFIED',
      }), { status: 200, headers: jsonHeaders })
    }
    if (u.endsWith('/api/v2/identity/verify')) {
      return new Response(JSON.stringify({
        verified: true, trusted_person_ref: 'tpr_abc', provider: 'synthetic_local_idp',
        assurance_level: 'SYNTHETIC_DEMO', verified_at: '2026-11-14T00:00:00Z',
        expires_at: '2027-02-14T00:00:00Z', revoked: false, is_mock_assurance: true,
      }), { status: 200, headers: jsonHeaders })
    }
    return new Response(JSON.stringify({}), { status: 200, headers: jsonHeaders })
  }
  try {
    const signupRes = await accountApi.v5Signup({
      email: 'v5payer@example.com', password: 'StrongPassword123!', fullName: 'Asha V5', role: 'payer',
    })
    assert.equal(signupRes.challenge_id, 'ch_1')
    const session = await accountApi.v5Login('payer', 'v5payer@example.com', 'StrongPassword123!')
    assert.equal(session.token, 'pg_v5_tok_123')
    assert.equal(session.profile.name, 'Asha V5')
    assert.equal(session.profile.role, 'payer')
    const assurance = await accountApi.identityVerify('pg_v5_tok_123', {
      fullName: 'Asha V5', syntheticDocumentRef: 'SYNTH-001', consentConfirmed: true,
    })
    assert.equal(assurance.verified, true)
    assert.equal(assurance.trusted_person_ref, 'tpr_abc')
    assert.equal(calls.length, 4)
    assert.ok(calls.some((c) => c.url.endsWith('/api/v2/safe-lock')))
  } finally {
    globalThis.fetch = origFetch
  }
})

test('standalone mock supports payer history filtering, personas, cold-start empty state, events, and guardian isolation', async (t) => {
  const { account, call } = await fixture(t)

  // Salaried persona has seeded 90-day records; cold_start has 0
  const salariedSession = await account('/session', { role: 'payer', identity_tag: 'salaried' })
  assert.equal(salariedSession.code, 200)
  const salariedToken = salariedSession.body.token

  const coldSession = await account('/session', { role: 'payer', identity_tag: 'cold_start' })
  assert.equal(coldSession.code, 200)
  const coldToken = coldSession.body.token

  const coldHistory = await call('/payments?limit=20&offset=0', coldToken)
  assert.equal(coldHistory.code, 200)
  assert.deepEqual(coldHistory.body, [])

  const salariedHistory = await call('/payments?limit=5&offset=0', salariedToken)
  assert.equal(salariedHistory.code, 200)
  assert.equal(salariedHistory.body.length, 5)
  assert.equal(salariedHistory.body[0].beneficiary_display_name, 'FreshMart Supermarket')
  assert.equal(salariedHistory.body[0].debited_amount_paise, salariedHistory.body[0].amount_paise)

  // Search across full history finds older entries beyond page 1
  const searchOld = await call('/payments?q=pg_demo_sl_0001&limit=5&offset=0', salariedToken)
  assert.equal(searchOld.code, 200)
  assert.equal(searchOld.body.length, 1)
  assert.equal(searchOld.body[0].id, 'pg_demo_sl_0001')

  // Recipient familiarity query (settled_only + before) returns only settled earlier transfers
  const priorElm = await call(
    '/payments?beneficiary_id=ben_demo_elm_landlord&settled_only=true&before=2026-11-09T00:00:00Z',
    salariedToken,
  )
  assert.equal(priorElm.code, 200)
  assert.equal(priorElm.body.length, 2)
  assert.ok(priorElm.body.every((p) => p.status === 'EXECUTED'))

  // Seeded events expose synthetic provenance without fabricating guardian approvals
  const seededEvents = await call('/payments/pg_demo_sl_0008/events', salariedToken)
  assert.equal(seededEvents.code, 200)
  assert.equal(seededEvents.body[0].event_type, 'SYNTHETIC_HISTORY_IMPORTED')
  assert.ok(seededEvents.body.every((ev) => !ev.event_type.includes('GUARDIAN')))

  // Cross-payer access is denied & guardian cannot pass payer history filters
  assert.equal((await call('/payments/pg_demo_sl_0008', coldToken)).code, 404)
  assert.equal((await call('/payments?q=FreshMart', demoTokens.guardian)).code, 403)
})

test('timeout moves zero funds, preserves pre-deadline approval on late browser check, and retries idempotently', async (t) => {
  const { call, create, advance } = await fixture(t)

  const initialBal = (await call('/account/balance', demoTokens.payer)).body.balance_paise
  const statusRes = await call('/guardian/status', demoTokens.payer)
  assert.equal(statusRes.code, 200)
  assert.equal(statusRes.body.has_guardian, true)
  assert.equal(statusRes.body.has_backup_guardian, false)

  // Case A: 30s timeout moves zero funds, rejects late approval, keeps parent unpaid on idempotent retry
  const timedOut = await create({ ...coerced, idempotency_key: 'timeout-case-a' })
  assert.equal(timedOut.status, 'AWAITING_GUARDIAN')
  advance(30_000)

  const lateApproval = await call(`/payments/${timedOut.id}/guardian/decision`, demoTokens.guardian, {
    decision: 'approve',
  })
  assert.equal(lateApproval.code, 409)

  const afterTimeout = await call(`/payments/${timedOut.id}`, demoTokens.payer)
  assert.equal(afterTimeout.body.status, 'AWAITING_FALLBACK_REVIEW')
  assert.equal(afterTimeout.body.debited_amount_paise, 0)
  assert.equal((await call('/account/balance', demoTokens.payer)).body.balance_paise, initialBal)

  // Repeated taps with the same retry idempotency key create only one child request and leave parent unpaid
  const retryBody = { idempotency_key: 'retry:timeout-case-a:tap-key-1' }
  const [retry1, retry2] = await Promise.all([
    call(`/payments/${timedOut.id}/retry`, demoTokens.payer, retryBody),
    call(`/payments/${timedOut.id}/retry`, demoTokens.payer, retryBody),
  ])
  assert.equal(retry1.code, 200)
  assert.equal(retry2.code, 200)
  assert.equal(retry1.body.id, retry2.body.id)
  assert.notEqual(retry1.body.id, timedOut.id)
  assert.equal(retry1.body.parent_payment_id, timedOut.id)
  assert.equal(retry1.body.status, 'AWAITING_GUARDIAN')
  assert.ok(retry1.body.reason_codes.includes('RETRY_OF_PARENT'))

  const originalStillUnpaid = await call(`/payments/${timedOut.id}`, demoTokens.payer)
  assert.equal(originalStillUnpaid.body.status, 'AWAITING_FALLBACK_REVIEW')
  assert.equal(originalStillUnpaid.body.debited_amount_paise, 0)
  assert.equal((await call('/account/balance', demoTokens.payer)).body.balance_paise, initialBal)

  // Case B: Approval accepted before deadline (t=28s) remains valid even if browser checks after 30s
  const approvedEarly = await create({ ...coerced, idempotency_key: 'pre-deadline-case-b' })
  advance(28_000)
  const validApproval = await call(`/payments/${approvedEarly.id}/guardian/decision`, demoTokens.guardian, {
    decision: 'approve',
  })
  assert.equal(validApproval.code, 200)
  assert.equal(validApproval.body.status, 'READY_TO_EXECUTE')

  // Browser countdown hits 0 three seconds later and sends fallback/activate + GET
  advance(3_000)
  const lateFallback = await call(`/payments/${approvedEarly.id}/fallback/activate`, demoTokens.payer, {})
  assert.equal(lateFallback.code, 409)
  const refreshed = await call(`/payments/${approvedEarly.id}`, demoTokens.payer)
  assert.equal(refreshed.body.status, 'READY_TO_EXECUTE')
  assert.equal(refreshed.body.debited_amount_paise, 0)
})





test('mock risk response keeps payer score private and omits unevaluated checks', async (t) => {
  const { call, create } = await fixture(t)
  const payment = await create(coerced)
  const path = `/payments/${payment.id}/risk`
  const payer = await call(path, demoTokens.payer)
  const guardian = await call(path, demoTokens.guardian)
  assert.equal(payer.code, 200)
  assert.equal(guardian.code, 200)
  assert.equal(typeof payer.body.risk_score, 'number')
  assert.equal(payer.body.risk_score, payment.risk_score)
  assert.equal('evaluation' in payer.body, false)
  assert.equal('evaluation' in guardian.body, false)
  assert.equal('risk_score' in guardian.body, false)
  assert.deepEqual(guardian.body.reasons, ['Transaction flagged for secondary security review'])
})

test('expanded Guardian review exposes only assigned payment amount, purpose and risk', async (t) => {
  const { call, create } = await fixture(t)
  const payment = await create(coerced)
  const path = `/payments/${payment.id}/guardian-review`
  const result = await call(path, demoTokens.guardian)
  assert.equal(result.code, 200)
  assert.equal(result.body.amount_paise, payment.amount_paise)
  assert.equal(result.body.purpose, payment.purpose)
  assert.equal(result.body.risk_score, payment.risk_score)
  assert.equal('beneficiary_id' in result.body, false)
  assert.equal('balance_paise' in result.body, false)
  assert.equal((await call(path, demoTokens.payer)).code, 403)
  assert.equal((await call(path, 'pauseguard-demo-unassigned-guardian')).code, 404)
  assert.equal((await call(path, 'invalid')).code, 401)
})
