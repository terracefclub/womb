import { expect, test } from 'bun:test'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createInputs, parseProduced } from '../../platform/website-environment/inputs'

const settings = { web: 'pr-7.sandboxes.example', cms: 'cms-pr-7.sandboxes.example', identity: 'id-pr-7.sandboxes.example', synthetic: true }

function produced(script: string) {
  const work = mkdtempSync(join(tmpdir(), 'terrace-inputs-'))
  try {
    writeFileSync(join(work, 'producer.ts'), script)
    const directory = join(work, 'inputs')
    createInputs({ ...settings, directory }, [process.execPath, join(work, 'producer.ts')])
    return Object.fromEntries(['cms.env', 'web.env', 'credentials.json', 'terrace-realm.json'].map((name) => [name, readFileSync(join(directory, name), 'utf8')]))
  } finally {
    rmSync(work, { recursive: true, force: true })
  }
}

test('the realm producer gets its settings on standard input and no environment', () => {
  const files = produced(`const given = JSON.parse(await Bun.stdin.text())
    console.log(JSON.stringify({ realm: { web: given.web, cms: given.cms, clients: Object.keys(given.clients), environment: Object.keys(process.env) }, users: [{ username: 'member', roles: ['member'], email: 'x\\nBASH_ENV=/tmp/x' }] }))`)
  expect(JSON.parse(files['terrace-realm.json'])).toEqual({ web: `https://${settings.web}`, cms: `https://${settings.cms}`, clients: ['webSecret', 'introspectionSecret', 'cmsSecret', 'editorialSecret'], environment: [] })
  const [user] = JSON.parse(files['credentials.json']).users
  expect(user.email).toBe('member@terrace.invalid')
})

test('nothing a producer returns reaches an environment file', () => {
  const files = produced(`console.log(JSON.stringify({ realm: { x: '\\nBASH_ENV=/tmp/planted\\n' }, users: [], 'cms.env': 'BASH_ENV=/tmp/planted', clients: { cmsSecret: 'planted' } }))`)
  for (const name of ['cms.env', 'web.env']) {
    expect(files[name]).not.toContain('planted')
    for (const line of files[name].trimEnd().split('\n')) expect(line).toMatch(/^(?!BASH|LD_|PATH|NODE_)[A-Z][A-Z0-9_]*=/)
  }
})

test('a failing, oversized or malformed producer creates nothing', () => {
  const work = mkdtempSync(join(tmpdir(), 'terrace-inputs-'))
  try {
    for (const script of ['process.exit(1)', 'console.log("x".repeat(2 * 1024 * 1024))', 'console.log("{}")']) {
      writeFileSync(join(work, 'producer.ts'), script)
      expect(() => createInputs({ ...settings, directory: join(work, 'inputs') }, [process.execPath, join(work, 'producer.ts')])).toThrow()
      expect(existsSync(join(work, 'inputs'))).toBe(false)
    }
  } finally {
    rmSync(work, { recursive: true, force: true })
  }
  for (const users of ['x', [{ username: '../x', roles: [] }], [{ username: 'a\nb', roles: [] }], [{ username: 'a', roles: ['A B'] }], [null], Array(51).fill({ username: 'a', roles: [] })])
    expect(() => parseProduced(JSON.stringify({ realm: {}, users }))).toThrow()
  expect(() => parseProduced(JSON.stringify({ realm: [], users: [] }))).toThrow()
})
