const {test}=require('node:test');const assert=require('node:assert/strict');const s=require('../lib/safety');
test('normalises contacts',()=>assert.equal(s.digits('+44 (7700) 900123'),'447700900123'));
test('UK quiet hours and Sunday',()=>{assert.equal(s.quiet(new Date('2026-12-09T21:00Z')),true);assert.equal(s.quiet(new Date('2026-12-09T12:00Z')),false);assert.equal(s.quiet(new Date('2026-12-13T12:00Z')),true);});
test('hard hourly cap',()=>{const now=new Date('2026-12-09T12:00Z');assert.equal(s.allowed(Array(15).fill(+now-1000),now),false);});
test('inbound required and recent',()=>{const now=new Date('2026-12-09T12:00Z');assert.equal(s.valid({phone_e164:'+447700900123',text:'Hello'},now),false);assert.equal(s.valid({phone_e164:'+447700900123',text:'Hello',last_inbound_at:now.toISOString()},now),true);});
test('parsing fails closed',()=>{assert.throws(()=>s.parse({direction:'unknown'}));assert.equal(s.parse({direction:'in',ts:'2026-12-09T12:00Z',text:'Hi'}).text,'Hi');});

test('parses current WhatsApp Web pre-plain-text rows', () => {
  const S = require('../lib/safety.js');
  const out = S.fromPre('[11:25 am, 29/11/2026] Sai Jyothis: ', 'Sai Jyothis', 'Hi', []);
  assert.equal(out.direction, 'out');
  assert.equal(new Date(out.ts).getHours(), 11);
  const inn = S.fromPre('[3:53 pm, 05/12/2026] +44 7700 900456: ', 'Sai Jyothis', 'Ok', []);
  assert.equal(inn.direction, 'in');
  assert.equal(new Date(inn.ts).getHours(), 15);
  assert.equal(new Date(S.fromPre('[12:10 am, 01/12/2026] X: ', 'Sai Jyothis', '', []).ts).getHours(), 0);
  assert.throws(() => S.fromPre('garbage', 'Sai Jyothis', '', []));
});
