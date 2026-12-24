// Creates one environment's private runtime inputs: fresh secrets, the two
// application environment files and a user-free realm from the reviewed TFC
// producer. Prints nothing from them. Never overwrites an existing directory.
import { randomBytes } from 'node:crypto'
import { existsSync, mkdirSync, renameSync, rmSync, writeFileSync } from 'node:fs'
import { productionRealm } from './identity/tools/production-realm'
import { syntheticIdentityRoles } from './identity/tools/realm-config'

type Settings = { directory: string; web: string; cms: string; identity: string; synthetic: boolean }

export function createInputs({ directory, web, cms, identity, synthetic }: Settings) {
  if (existsSync(directory)) throw Error('exists')
  const staged = `${directory}.new`
  rmSync(staged, { recursive: true, force: true })
  mkdirSync(staged, { mode: 0o700 })
  const secret = () => randomBytes(32).toString('hex')
  const write = (name: string, value: string) => writeFileSync(`${staged}/${name}`, value, { mode: 0o400, flag: 'wx' })
  const lines = (values: Record<string, string>) => Object.entries(values).map(([key, value]) => `${key}=${value}\n`).join('')
  const clients = { webSecret: secret(), introspectionSecret: secret(), cmsSecret: secret(), editorialSecret: secret() }
  const issuer = `https://${identity}/realms/terrace`
  const intake = secret()
  const member = { MEMBER_AUTH_ISSUER: issuer, MEMBER_AUTH_CLIENT_ID: 'terrace-web' }
  write('terrace-realm.json', JSON.stringify(productionRealm(`https://${web}`, `https://${cms}`, clients)))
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
    const users = syntheticIdentityRoles.map(user => ({ ...user, email: `${user.username}@terrace.invalid`, password: secret() }))
    write('credentials.json', JSON.stringify({ adminPassword, users }))
    write('keycloak.env', `KC_BOOTSTRAP_ADMIN_USERNAME=gateway-fixture-bootstrap\nKC_BOOTSTRAP_ADMIN_PASSWORD=${adminPassword}\n`)
  }
  renameSync(staged, directory)
}

if (import.meta.main) {
  try { createInputs(JSON.parse(process.argv[2])) }
  catch {
    console.error('Environment inputs were not created: the directory exists or the settings are invalid.')
    process.exitCode = 1
  }
}
