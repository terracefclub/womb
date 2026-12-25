// Runs the website's realm producer. In a sandbox that is unmerged code, so this is a process of its own, without
// privileges, secrets of others or files: settings arrive on standard input and only data leaves (inputs.ts checks it).
import { productionRealm } from './identity/tools/production-realm'
import { syntheticIdentityRoles } from './identity/tools/realm-config'

const { web, cms, clients } = JSON.parse(await Bun.stdin.text())
await Bun.write(Bun.stdout, JSON.stringify({ realm: productionRealm(web, cms, clients), users: syntheticIdentityRoles }))
