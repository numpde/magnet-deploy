const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
require('../generation-funnel.js');

const metadata = { illustrative: true, sample: { name: 'Ethanol', formula: 'C2H6O', smiles: 'CCO' } };
const ethanol = { smiles: 'CCO', canon_smiles: 'CCO', is_valid: true, is_sum_ok: true, is_match: true };
const ether = { smiles: 'COC', canon_smiles: 'COC', is_valid: true, is_sum_ok: true, is_match: false };
const methane = { smiles: 'C', canon_smiles: 'C', is_valid: true, is_sum_ok: false, is_match: false };
const invalid = { smiles: 'C1', canon_smiles: null, is_valid: false, is_sum_ok: false, is_match: false };
const records = [ethanol, ether, methane, { ...ethanol, smiles: 'OCC' }, invalid];
const input = { ...metadata, attempts: records };
const unchanged = structuredClone(input);
const pool = GenerationFunnel.summarize(input);
assert.deepEqual(input, unchanged, 'Summarizing must preserve source records.');
assert.equal(pool.attempts.length, 5);
assert.equal(pool.parsed.length, 4);
assert.equal(pool.formulaMatched.length, 3);
assert.equal(pool.hypotheses.length, 2);
assert.deepEqual(pool.hypotheses[0].map(attempt => attempt.number), [1, 4], 'Different SMILES for the same identity must merge.');
assert.equal(pool.hypotheses[0].length / pool.attempts.length, 2 / 5, 'Frequency retains rejected attempts in its denominator.');
assert.equal(pool.parsed.length + pool.invalid.length, pool.attempts.length);
assert.equal(pool.formulaMatched.length + pool.formulaMismatch.length, pool.parsed.length);
assert.equal(pool.hypotheses.flat().length, pool.formulaMatched.length, 'Grouping must preserve all formula-matched outputs.');
assert.equal(GenerationFunnel.summarize({ ...metadata, attempts: [] }).hypotheses.length, 0);
assert.equal(GenerationFunnel.summarize({ ...metadata, attempts: [methane, invalid] }).formulaMatched.length, 0);

for (const attempt of [
  { ...ethanol, is_valid: 'true' },
  { ...invalid, is_sum_ok: true },
  { ...methane, is_match: true },
  { ...invalid, canon_smiles: 'C' },
  { ...ethanol, canon_smiles: '' },
]) assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [attempt] }), TypeError);
assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [{ ...ethanol, is_valid: 'PRIVATE_VALUE' }] }),
  error => error instanceof TypeError && error.message.includes('is_valid') && !error.message.includes('PRIVATE_VALUE'));
assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [ethanol, { ...ethanol, is_match: false }] }), /same molecular identity/);
assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [ethanol, { ...ether, is_match: true }] }), /more than one distinct molecular hypothesis/);

const page = fs.readFileSync(require.resolve('../index.html'), 'utf8');
const data = JSON.parse(page.match(/<script id="generation-data" type="application\/json">([\s\S]*?)<\/script>/)[1]);
const example = GenerationFunnel.summarize(data);
assert.equal(example.parsed.length + example.invalid.length, example.attempts.length);
assert.equal(example.formulaMatched.length + example.formulaMismatch.length, example.parsed.length);
assert.equal(example.hypotheses.flat().length, example.formulaMatched.length);
process.stdout.write(`Generation funnel: ${example.attempts.length} attempts; filtering and identity grouping conserve output counts.\n`);

async function checkRendererSharing() {
  const scripts = [];
  const context = vm.createContext({ document: {
    createElement: () => ({ remove() {} }),
    head: { append: script => scripts.push(script) },
  } });
  vm.runInContext(fs.readFileSync(require.resolve('../rdkit-loader.js'), 'utf8'), context);
  const first = context.loadRDKit();
  assert.equal(first, context.loadRDKit(), 'Concurrent consumers share one pending load.');
  assert.equal(scripts.length, 1);
  const failure = new Error('test network failure');
  scripts[0].onerror(failure);
  await assert.rejects(first, error => error === failure);
  const retry = context.loadRDKit();
  assert.equal(scripts.length, 2, 'A failed load must allow a real retry.');
  let initializations = 0;
  const module = {};
  context.initRDKitModule = async () => { initializations++; return module; };
  scripts[1].onload();
  assert.equal(await retry, module);
  assert.equal(await context.loadRDKit(), module);
  assert.equal(initializations, 1, 'The funnel and walkthrough reuse one WebAssembly module.');
}
checkRendererSharing().then(() => process.stdout.write('RDKit loader: shared initialization and network-failure retry pass.\n'))
  .catch(error => { process.stderr.write(`${error.stack}\n`); process.exitCode = 1; });
