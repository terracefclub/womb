// From Womb, pass the Documenso checkout after its patch-package postinstall.
// node platform/documenso/source/checks/test_documenso_zod_bounds.cjs /absolute/path/to/documenso
const assert = require('node:assert/strict')
const { createRequire } = require('node:module')
const path = require('node:path')
const test = require('node:test')
const { pathToFileURL } = require('node:url')

assert.equal(process.argv.length, 3, 'Pass the workspace containing the patched Zod install')
const workspace = path.resolve(process.argv[2])
const fromWorkspace = createRequire(path.join(workspace, 'package.json'))
assert.equal(fromWorkspace('zod/package.json').version, '3.25.76')
const zodRoot = path.dirname(fromWorkspace.resolve('zod/package.json'))

for (const [name, namespace] of [
  ['CommonJS', Promise.resolve(fromWorkspace('zod'))],
  ['ES modules', import(pathToFileURL(path.join(zodRoot, 'index.js')).href)],
]) {
  test(`${name} rejects array maximum and exact upper bounds before refinements`, async () => {
    const { z } = await namespace
    let elementCalls = 0
    let arrayCalls = 0
    const element = z.string().refine(() => ++elementCalls > 0)
    const bounded = z.array(element).max(2, 'Choose at most two').refine(() => ++arrayCalls > 0)
    const schema = z.object({ values: bounded })
    const result = schema.safeParse({ values: ['one', 'two', 'three'] })
    const asyncResult = await schema.safeParseAsync({ values: ['one', 'two', 'three'] })
    for (const invalid of [result, asyncResult]) {
      assert.equal(invalid.success, false)
      assert.deepEqual(invalid.error.issues.map(({ code, path, message }) => ({ code, path, message })), [
        { code: 'too_big', path: ['values'], message: 'Choose at most two' },
      ])
    }
    const exact = z.array(element).length(2).safeParse(['one', 'two', 'three'])
    assert.equal(exact.success, false)
    assert.equal(exact.error.issues.length, 1)
    assert.equal(exact.error.issues[0].code, 'too_big')
    assert.equal(exact.error.issues[0].exact, true)
    assert.deepEqual([elementCalls, arrayCalls], [0, 0])
    assert.deepEqual(bounded.parse(['one', 'two']), ['one', 'two'])
    assert.deepEqual([elementCalls, arrayCalls], [2, 1])
  })

  test(`${name} still checks array elements and reports lower bounds`, async () => {
    const { z } = await namespace
    const schema = z.array(z.string()).min(2).max(3)
    const tooShort = schema.safeParse([null])
    const wrongElement = await schema.safeParseAsync(['one', null])
    assert.equal(tooShort.success, false)
    assert.deepEqual(tooShort.error.issues.map(({ code }) => code), ['too_small', 'invalid_type'])
    assert.equal(wrongElement.success, false)
    assert.deepEqual(wrongElement.error.issues.map(({ code, path }) => ({ code, path })), [
      { code: 'invalid_type', path: [1] },
    ])
  })

  test(`${name} rejects set upper bounds before parsing values`, async () => {
    const { z } = await namespace
    let valueCalls = 0
    const value = z.string().transform(text => {
      valueCalls++
      return text.toUpperCase()
    })
    const bounded = z.set(value).max(1)
    const syncResult = bounded.safeParse(new Set(['one', 'two']))
    const asyncResult = await z.set(value).size(1).safeParseAsync(new Set(['one', 'two']))
    for (const invalid of [syncResult, asyncResult]) {
      assert.equal(invalid.success, false)
      assert.deepEqual(invalid.error.issues.map(({ code, type, maximum }) => ({ code, type, maximum })), [
        { code: 'too_big', type: 'set', maximum: 1 },
      ])
    }
    assert.equal(valueCalls, 0)
    assert.deepEqual(await bounded.parseAsync(new Set(['one'])), new Set(['ONE']))
    assert.equal(valueCalls, 1)
    const wrongValue = bounded.safeParse(new Set([null]))
    assert.equal(wrongValue.success, false)
    assert.equal(wrongValue.error.issues[0].code, 'invalid_type')
  })

  test(`${name} preserves valid alternatives and unbounded collection parsing`, async () => {
    const { z } = await namespace
    const schema = z.union([z.array(z.string()).max(1), z.array(z.string()).max(2)])
    assert.deepEqual(schema.parse(['one', 'two']), ['one', 'two'])
    const object = z.object({ value: z.number() })
    assert.deepEqual(z.array(object).parse([{ value: 1 }, { value: 2 }]), [{ value: 1 }, { value: 2 }])
    const map = z.map(z.string(), z.number())
    assert.deepEqual(map.parse(new Map([['one', 1]])), new Map([['one', 1]]))
    assert.equal(map.safeParse(new Map([['one', '1']])).success, false)
  })
}
