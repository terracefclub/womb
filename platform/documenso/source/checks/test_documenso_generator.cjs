const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

assert.equal(process.argv.length, 3, 'Pass the patched directoryHelper.js file')
const { DirectoryHelper } = require(path.resolve(process.argv[2]))
const base = fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'documenso-generator-'))

try {
  const output = path.join(base, 'generated', 'zod')
  const nested = path.join(output, 'nested')
  fs.mkdirSync(nested, { recursive: true })
  fs.writeFileSync(path.join(nested, 'stale.ts'), 'synthetic fixture')
  DirectoryHelper.removeDir(output)
  assert.equal(fs.existsSync(output), false)

  DirectoryHelper.removeDir(output)
  DirectoryHelper.createDir(output)
  assert.deepEqual(fs.readdirSync(output), [])

  const file = path.join(base, 'outside.ts')
  fs.writeFileSync(file, 'synthetic fixture')
  const link = path.join(base, 'output-link')
  fs.symlinkSync(output, link)
  for (const invalid of [file, link]) {
    assert.throws(() => DirectoryHelper.removeDir(invalid), /Error while deleting old data.*Expected a directory/)
    assert(fs.existsSync(invalid))
  }
  assert(fs.existsSync(output))
  console.log('Documenso directory cleanup checks passed.')
} finally {
  fs.rmSync(base, { recursive: true })
}
