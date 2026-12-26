// Build-time only: adds the reviewed Documenso, Windmill and Vaultwarden clients to
// the realm template. A stand-in passes each factory's checks; the sops-nix
// placeholder then takes its place, so the output holds no secret.
import { productionRealm } from './identity/tools/production-realm'
import { documensoClient } from './applications/documenso'
import { windmillClient } from './applications/windmill'
import { vaultwardenClient } from './applications/vaultwarden'

type Application = { origin: string; secret: string }
const [web, cms, placeholders, applications] = process.argv.slice(2)
const origins: Record<string, Application> = JSON.parse(applications ?? '')
const factories = { documenso: documensoClient, windmill: windmillClient, vaultwarden: vaultwardenClient }
const realm = productionRealm(web!, cms!, JSON.parse(placeholders ?? ''))
const clients = Object.entries(factories).map(([name, factory]) => {
  const { origin, secret } = origins[name]!
  // terrace-identity-admin reconciles every key it is given, and it does not know `name`.
  const { name: _, ...client } = factory(origin, 'stand-in-'.repeat(5)) as Record<string, unknown>
  return { ...client, secret }
})
process.stdout.write(JSON.stringify({ ...realm, clients: [...realm.clients, ...clients] }, null, 2) + '\n')
