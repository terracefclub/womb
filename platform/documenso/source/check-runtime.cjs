/* Exercise the candidate runtime without a listener or database. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const { createRequire } = require('node:module')
const net = require('node:net')
const path = require('node:path')
const { pathToFileURL } = require('node:url')

async function check() {
  const app = createRequire(path.resolve('package.json'))
  for (const file of [
    'build/server/main.js',
    'build/server/index.js',
    'build/server/hono/server/router.js',
    'build/server/hono/server/load-context.js',
    '../../packages/prisma/schema.prisma',
    '../../packages/prisma/migrations/20230830053354_add_service_user/migration.sql',
    '../../packages/prisma/migrations/20240205120648_create_delete_account/migration.sql',
  ]) {
    assert(fs.statSync(file).isFile())
  }
  assert(fs.readdirSync('build/client/assets').some(file => file.endsWith('.js')))
  assert(fs.statSync('public').isDirectory())

  const { z } = app('zod')
  const { extendApi, generateSchema } = app('@anatine/zod-openapi')
  const field = extendApi(z.string().min(1), { example: 'Terrace' })
  const schema = generateSchema(z.object({ recipient: field }))
  assert.equal(schema.properties.recipient.type, 'string')
  assert.equal(schema.properties.recipient.example, 'Terrace')
  assert.equal(schema.properties.recipient.minLength, 1)
  assert.deepEqual(schema.required, ['recipient'])

  const bcrypt = app('@node-rs/bcrypt')
  const fixture = 'offline-contract-test'
  assert(await bcrypt.compare(fixture, await bcrypt.hash(fixture, 4)))
  const { Canvas } = app('@documenso/skia-canvas')
  assert.equal(new Canvas(1, 1).getContext('2d').canvas.width, 1)
  const sharp = app('sharp')
  const png = await sharp({ create: { width: 1, height: 1, channels: 3, background: 'red' } }).png().toBuffer()
  assert.equal((await sharp(png).metadata()).format, 'png')
  for (const type of ['fits', 'magick', 'pdf']) {
    assert.equal(sharp.format[type].input.file, false)
    assert.equal(sharp.format[type].input.buffer, false)
  }
  for (const type of ['jpeg', 'webp']) {
    const logo = await sharp(png).resize(8, 8).toFormat(type).toBuffer()
    assert.equal((await sharp(logo).metadata()).format, type)
    const roundtrip = await sharp(logo).png().toBuffer()
    assert.equal((await sharp(roundtrip).metadata()).width, 8)
  }
  const svg = Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><circle cx="4" cy="4" r="3"/></svg>')
  assert.equal((await sharp(await sharp(svg).png().toBuffer()).metadata()).format, 'png')
  assert(app('aws-crt').io)
  const { PrismaClient } = app('@prisma/client')
  assert.equal(typeof PrismaClient, 'function')
  assert(fs.statSync(process.env.PRISMA_QUERY_ENGINE_LIBRARY).isFile())
  app(process.env.PRISMA_QUERY_ENGINE_LIBRARY)
  const satoriModule = app('satori')
  const satori = satoriModule.default ?? satoriModule
  const { createElement } = app('react')
  const font = fs.readFileSync('public/fonts/inter-regular.ttf')
  const card = await satori(createElement('div', { style: { display: 'flex', boxSizing: 'border-box' } }, 'Signed'), {
    width: 1200, height: 630, fonts: [{ name: 'Inter', data: font }],
  })
  assert.match(card, /<svg [^>]*width="1200" height="630"/)
  assert.match(card, /<path /)
  const { P12Signer } = await import(pathToFileURL(app.resolve('@libpdf/core')).href)
  assert.equal(typeof P12Signer.create, 'function')

  Object.assign(process.env, {
    NODE_ENV: 'production',
    PORT: '3000',
    NEXT_PUBLIC_WEBAPP_URL: 'http://localhost:3000',
    NEXT_PRIVATE_INTERNAL_WEBAPP_URL: 'http://localhost:3000',
    NEXTAUTH_SECRET: 'offline-contract-fixture-only-no-login',
    NEXT_PRIVATE_ENCRYPTION_KEY: 'CAFEBABE',
    NEXT_PRIVATE_ENCRYPTION_SECONDARY_KEY: 'DEADBEEF',
    NEXT_PRIVATE_DATABASE_URL: 'postgresql://fixture:fixture@localhost/fixture?host=/nonexistent',
    NEXT_PRIVATE_DIRECT_DATABASE_URL: 'postgresql://fixture:fixture@localhost/fixture?host=/nonexistent',
    NEXT_PRIVATE_JOBS_PROVIDER: 'local',
    NEXT_PUBLIC_UPLOAD_TRANSPORT: 'database',
    DOCUMENSO_DISABLE_TELEMETRY: 'true',
  })
  globalThis.fetch = () => { throw new Error('network prohibited') }
  net.Socket.prototype.connect = () => { throw new Error('network prohibited') }
  net.Server.prototype.listen = function (options) {
    assert.equal(typeof options === 'object' ? options.port : options, 3000)
    fs.writeSync(3, JSON.stringify({
      entry: 'build/server/main.js', port: 3000, reachedListen: true,
      nativeModules: ['bcrypt', 'skia-canvas', 'sharp', 'aws-crt', 'prisma'],
    }) + '\n')
    process.exit(0)
  }
  await import(pathToFileURL(path.resolve('build/server/main.js')).href)
  throw new Error('startup did not request a listener')
}

check().catch(() => {
  process.stderr.write('Documenso offline runtime contract failed.\n')
  process.exitCode = 1
})
