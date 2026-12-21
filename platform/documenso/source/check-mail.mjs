import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import net from 'node:net';
import { createTransport } from 'nodemailer';

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === '@documenso/lib/utils/env') {
      return { url: 'data:text/javascript,export function env(){}', shortCircuit: true };
    }
    if (specifier === './normalize-headers') {
      return nextResolve('./normalize-headers.ts', context);
    }
    return nextResolve(specifier, context);
  }
});

const { MailChannelsTransport } = await import('./mailchannels.ts');
net.Socket.prototype.connect = () => { throw new Error('Network prohibited'); };
const calls = [];
const endpoint = 'https://mock-mailchannels.invalid/send';
let response = new Response(null, { status: 202 });
globalThis.fetch = async (url, request) => {
  assert.equal(url, endpoint);
  assert.equal(request.method, 'POST');
  calls.push(JSON.parse(request.body));
  return response;
};
const transport = createTransport(MailChannelsTransport.makeTransport({ endpoint }));
const fixture = {
  from: 'Fixture Sender <sender@example.invalid>',
  to: [[{ address: 'first@example.invalid', name: 'First' }], 'Second <second@example.invalid>'],
  cc: 'cc@example.invalid',
  bcc: 'bcc@example.invalid',
  replyTo: 'reply@example.invalid',
  subject: 'Synthetic message',
  text: 'Offline MailChannels fixture',
};
const info = await transport.sendMail(fixture);
const [payload] = calls;
assert.deepEqual(payload.from, { email: 'sender@example.invalid', name: 'Fixture Sender' });
assert.equal(payload.reply_to.email, fixture.replyTo);
assert.deepEqual(payload.personalizations[0].to, [
  { email: 'first@example.invalid', name: 'First' },
  { email: 'second@example.invalid', name: 'Second' },
]);
assert.equal(payload.personalizations[0].cc[0].email, fixture.cc);
assert.equal(payload.personalizations[0].bcc[0].email, fixture.bcc);
assert.equal(info.envelope.from, 'sender@example.invalid');
assert.deepEqual(info.accepted, ['first@example.invalid', 'second@example.invalid', fixture.cc, fixture.bcc]);

await assert.rejects(transport.sendMail({ ...fixture, to: undefined }), /Missing required fields/);
await assert.rejects(transport.sendMail({ ...fixture, to: 'Empty: ;' }), /Missing required recipients/);
assert.equal(calls.length, 1);
const group = await transport.sendMail({
  ...fixture, to: 'Group: A <a@example.invalid>, b@example.invalid;',
});
const members = ['a@example.invalid', 'b@example.invalid'];
assert.deepEqual(calls[1].personalizations[0].to.map(entry => entry.email), members);
assert.deepEqual(group.accepted, [...members, fixture.cc, fixture.bcc]);
response = Response.json({ message: 'offline rejection' }, { status: 400 });
await assert.rejects(transport.sendMail(fixture), /MailChannels error: offline rejection/);
response = new Response('not JSON', { status: 502 });
await assert.rejects(transport.sendMail(fixture), SyntaxError);
assert.equal(calls.length, 4);
