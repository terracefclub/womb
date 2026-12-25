// Creates one environment's private runtime inputs: fresh secrets, the two
// application environment files and a user-free realm. Prints nothing from them.
// Never overwrites an existing directory. The realm comes from the website's own
// producer (realm.ts, a separate process): it is data here, checked and written as
// JSON, and no name or value in the environment files is ever its choice.
import { randomBytes } from 'node:crypto'
import { existsSync, mkdirSync, renameSync, rmSync, writeFileSync } from 'node:fs'

type Settings = { directory: string; web: string; cms: string; identity: string; synthetic: boolean }

type User = { username: string; roles: string[] }
const name = (value: unknown): value is string => typeof value === 'string' && /^[a-z][a-z0-9-]{0,63}$/.test(value)

export function parseProduced(output: string): { realm: object; users: User[] } {
  const { realm, users } = JSON.parse(output)
  if (!realm || typeof realm !== 'object' || Array.isArray(realm)) throw Error('realm')
  if (!Array.isArray(users) || users.length > 50 || !users.every((user) => name(user?.username) && Array.isArray(user.roles) && user.roles.every(name))) throw Error('users')
  // Only the two known fields go on.
  return { realm, users: users.map(({ username, roles }: User) => ({ username, roles })) }
}

function produce(command: string[], settings: object) {
  const result = Bun.spawnSync(command, { stdin: Buffer.from(JSON.stringify(settings)), stdout: 'pipe', stderr: 'ignore', env: {}, cwd: '/', timeout: 60_000, maxBuffer: 1024 * 1024 })
  if (!result.success) throw Error('producer')
  return parseProduced(result.stdout.toString())
}

export function createInputs({ directory, web, cms, identity, synthetic }: Settings, producer: string[]) {
  if (existsSync(directory)) throw Error('exists')
  const staged = `${directory}.new`
  rmSync(staged, { recursive: true, force: true })
  mkdirSync(staged, { mode: 0o700 })
  const secret = () => randomBytes(32).toString('hex')
  const write = (name: string, value: string) => writeFileSync(`${staged}/${name}`, value, { mode: 0o400, flag: 'wx' })
  const lines = (values: Record<string, string>) => Object.entries(values).map(([key, value]) => `${key}=${value}\n`).join('')
  const clients = { webSecret: secret(), introspectionSecret: secret(), cmsSecret: secret(), editorialSecret: secret() }
  const { realm, users: accounts } = produce(producer, { web: `https://${web}`, cms: `https://${cms}`, clients })
  const issuer = `https://${identity}/realms/terrace`
  const intake = secret()
  const member = { MEMBER_AUTH_ISSUER: issuer, MEMBER_AUTH_CLIENT_ID: 'terrace-web' }
  write('terrace-realm.json', JSON.stringify(realm))
  write('db-password', secret())
  write('cms.env', lines({
    PAYLOAD_SECRET: secret(), CMS_PUBLIC_DEPLOYMENT: '1', CMS_ORIGIN: `https://${cms}`,
    CMS_AUTH_ISSUER: issuer, CMS_AUTH_CLIENT_ID: 'terrace-cms', CMS_AUTH_AUDIENCE: 'terrace-editorial',
    CMS_AUTH_CLIENT_SECRET: clients.cmsSecret, CMS_AUTH_INTROSPECTION_CLIENT_ID: 'terrace-editorial',
    CMS_AUTH_INTROSPECTION_SECRET: clients.editorialSecret, ...member, MEMBER_AUTH_AUDIENCE: 'terrace-community',
    MEMBER_AUTH_INTROSPECTION_CLIENT_ID: 'terrace-community', MEMBER_AUTH_INTROSPECTION_SECRET: clients.introspectionSecret,
    LIFECYCLE_INTAKE_SECRET: intake,
  }))
  write('web.env', lines({
    CMS_ORIGIN: `https://${cms}`, CONTENT_SOURCE: 'cms', ORIGIN: `https://${web}`, MEMBER_AUTH_ORIGIN: `https://${web}`,
    ...member, MEMBER_AUTH_CLIENT_SECRET: clients.webSecret, LIFECYCLE_INTAKE_SECRET: intake,
  }))
  if (synthetic) {
    // Synthetic accounts and a one-use Keycloak administrator that the seed step deletes. Never for production.
    const adminPassword = secret()
    const users = accounts.map(user => ({ ...user, email: `${user.username}@terrace.invalid`, password: secret() }))
    write('credentials.json', JSON.stringify({ adminPassword, users }))
    write('keycloak.env', `KC_BOOTSTRAP_ADMIN_USERNAME=gateway-fixture-bootstrap\nKC_BOOTSTRAP_ADMIN_PASSWORD=${adminPassword}\n`)
  }
  renameSync(staged, directory)
}

if (import.meta.main) {
  try { createInputs(JSON.parse(process.argv[2]), process.argv.slice(3)) }
  catch {
    console.error('Environment inputs were not created: the directory exists or the settings are invalid.')
    process.exitCode = 1
  }
}
