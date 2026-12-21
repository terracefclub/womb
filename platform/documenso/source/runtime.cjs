/* Select the installed production graph of the Remix workspace using the pinned npm resolver. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Arborist = require(process.argv[2])

async function select() {
  assert.equal(process.cwd(), process.env.out)
  assert.match(process.cwd(), /^\/nix\/store\/[a-z0-9]{32}-terrace-documenso-runtime-[0-9.]+$/)
  const tree = await new Arborist({ path: process.cwd(), offline: true }).loadActual()
  const remix = tree.inventory.get('apps/remix')
  assert.equal(remix.package.name, '@documenso/remix')
  const keep = new Set([tree, remix])
  for (const pkg of keep) {
    if (pkg.isLink) keep.add(pkg.target)
    for (const edge of pkg.edgesOut.values()) {
      if (edge.dev || edge.workspace) continue
      if (edge.peer && edge.optional && ['next', 'tsx'].includes(edge.name)) continue
      if (pkg === tree && edge.name === 'patch-package') continue
      // Match the release Dockerfile's removal of the email CLI and esbuild.
      if (pkg.name === 'react-email' && edge.name === 'esbuild') continue
      if (!edge.to && edge.optional) continue
      assert(edge.to, 'missing production dependency: ' + edge.name)
      keep.add(edge.to)
    }
  }
  for (const pkg of keep) {
    for (let parent = pkg.parent; parent; parent = parent.parent) keep.add(parent)
  }
  const omit = [...tree.inventory.values()].filter(pkg => !keep.has(pkg))
  for (const pkg of omit.sort((a, b) => b.path.length - a.path.length)) {
    const rel = path.relative(process.cwd(), pkg.path)
    assert(rel && !rel.startsWith('..') && !path.isAbsolute(rel))
    fs.rmSync(pkg.path, { recursive: true, force: true })
  }
  for (const name of ['next', 'vite', '@lingui/cli', 'turbo', 'esbuild']) {
    assert(!fs.existsSync('node_modules/' + name), 'unexpected tool: ' + name)
  }
}

select().catch(error => {
  console.error('Runtime selection failed:', error.message)
  process.exitCode = 1
})
