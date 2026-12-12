const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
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
assert.deepEqual(pool.attempts.map(attempt => attempt.smiles), records.map(attempt => attempt.smiles));
assert.deepEqual(pool.parsed.map(attempt => attempt.number), [1, 2, 3, 4]);
assert.deepEqual(pool.invalid.map(attempt => attempt.number), [5]);
assert.deepEqual(pool.formulaMatched.map(attempt => attempt.number), [1, 2, 4]);
assert.deepEqual(pool.formulaMismatch.map(attempt => attempt.number), [3]);
assert.deepEqual(pool.hypotheses.map(group => group.map(attempt => attempt.number)), [[1, 4], [2]]);
assert.equal(GenerationFunnel.summarize({ ...metadata, attempts: [] }).hypotheses.length, 0);
assert.equal(GenerationFunnel.summarize({ ...metadata, attempts: [methane, invalid] }).formulaMatched.length, 0);
const tied = GenerationFunnel.summarize({ ...metadata, attempts: [ether, ethanol] });
assert.deepEqual(tied.hypotheses.map(group => group[0].smiles), ['COC', 'CCO'], 'Equal-frequency hypotheses retain provider return order.');
assert.throws(() => GenerationFunnel.summarize({ ...metadata, illustrative: false, attempts: [] }), TypeError);
for (const source of [{ provider: '', path: 'result.json' }, { provider: 'NMRPeak', path: '   ' }]) {
  assert.throws(() => GenerationFunnel.summarize({ ...metadata, illustrative: false, source, attempts: [] }), TypeError);
}
const variant = { ...ethanol, smiles: 'OCC', variant_of: 1 };
assert.equal(GenerationFunnel.summarize({ ...metadata, attempts: [ethanol, variant] }).hypotheses[0].length, 2);
for (const record of [{ ...variant, variant_of: 2 }, { ...variant, variant_of: 0 }, { ...ether, variant_of: 1 }]) {
  assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [ethanol, record] }), TypeError);
}
assert.throws(() => GenerationFunnel.summarize({ ...metadata, illustrative: false,
  source: { provider: 'NMRPeak', path: 'result.json' }, attempts: [ethanol, variant] }), TypeError);

for (const attempt of [
  { ...invalid, is_sum_ok: true },
  { ...methane, is_match: true },
  { ...invalid, canon_smiles: 'C' },
  { ...ethanol, canon_smiles: '' },
]) assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [attempt] }), TypeError);
assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [{ ...ethanol, is_valid: 'PRIVATE_VALUE' }] }),
  error => error instanceof TypeError && error.message.includes('is_valid') && !error.message.includes('PRIVATE_VALUE'));
assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [ethanol, { ...ethanol, is_match: false }] }), TypeError);
assert.throws(() => GenerationFunnel.summarize({ ...metadata, attempts: [ethanol, { ...ether, is_match: true }] }), TypeError);

const page = fs.readFileSync(require.resolve('../index.html'), 'utf8');
const data = JSON.parse(page.match(/<script id="generation-data" type="application\/json">([\s\S]*?)<\/script>/)[1]);
const example = GenerationFunnel.summarize(data);
const sourceFile = path.resolve(path.dirname(require.resolve('../index.html')), data.source.path);
const captured = JSON.parse(fs.readFileSync(sourceFile, 'utf8'));
assert.equal(data.source.provider, 'NMRPeak');
assert.equal(captured.schema_id, 'nmrpeak.structure_candidates.result.v1');
const original = example.attempts.filter(attempt => attempt.variant_of === undefined);
assert.deepEqual(original.map(attempt => attempt.smiles), captured.candidates.map(candidate => candidate.generated_smiles),
  'Real records preserve every returned output, byte-for-byte and in source order.');
const summaries = JSON.parse(fs.readFileSync(path.resolve(path.dirname(sourceFile), '../../counts/summary.json'), 'utf8'));
const expected = summaries.find(summary => summary.provider === data.source.provider);
const observed = GenerationFunnel.summarize({ ...data, attempts: original });
assert.deepEqual({ total: observed.attempts.length, invalid: observed.invalid.length, parsed: observed.parsed.length,
  retained: observed.formulaMatched.length, mismatch: observed.formulaMismatch.length,
  distinct: observed.hypotheses.length, matches: observed.attempts.filter(attempt => attempt.is_match).length },
{ total: expected.before, invalid: expected.invalid, parsed: expected.before - expected.invalid,
  retained: expected.retained, mismatch: expected.wrong_formula, distinct: expected.distinct, matches: expected.exact });
process.stdout.write(`Generation funnel: ${example.attempts.length} outputs; filtering and identity grouping conserve output counts.\n`);

async function checkRendererSharing() {
  const scripts = [];
  const context = vm.createContext({ document: {
    createElement: () => ({ remove() {} }),
    head: { append: script => scripts.push(script) },
  } });
  vm.runInContext(fs.readFileSync(require.resolve('../rdkit-loader.js'), 'utf8'), context);
  const first = context.loadRDKit();
  const concurrent = context.loadRDKit();
  assert.equal(scripts.length, 1);
  const failure = new Error('test network failure');
  scripts[0].onerror(failure);
  await Promise.all([first, concurrent].map(pending => assert.rejects(pending)));
  const retry = context.loadRDKit();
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
