const assert = require('node:assert/strict');
require('../smiles/grimace-decoder.js');
require('../smiles/rdkit-traversal.js');
require('../smiles/walkthrough.js');

let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => { input += chunk; });
process.stdin.on('end', () => {
  let prefixes = 0;
  for (const fixture of JSON.parse(input)) {
    const graph = SmilesWalkthrough.prepareGraph(fixture.molecule, fixture.molblock);
    const decoder = new GrimaceDecoder(graph);
    const queue = [decoder.initial()], seen = new Set(['']);
    for (let index = 0; index < queue.length; index++) {
      const frontier = queue[index], prefix = frontier[0].prefix;
      const expected = fixture.prefixes[prefix];
      assert.ok(expected, `JS-only prefix ${prefix} for ${fixture.smiles}`);
      const unchanged = structuredClone(frontier);
      const choices = decoder.choices(frontier);
      assert.deepEqual([...choices.keys()], expected.choices, `${fixture.smiles}, prefix ${prefix}`);
      assert.equal(decoder.isTerminal(frontier), expected.terminal, `${fixture.smiles}, prefix ${prefix}`);
      if (expected.terminal) for (const state of frontier) {
        assert.equal(state.visited.size, graph.atoms.length, 'Completion must visit every atom');
        assert.equal(state.pending.size, 0, 'Completion must close every ring');
        assert.equal(state.openRings.size, 0, 'Ring highlights must close with the emitted labels');
      }
      assert.deepEqual(frontier, unchanged, 'Discovering choices must not mutate history');
      for (const successor of choices.values()) {
        const nextPrefix = successor[0].prefix;
        assert.ok(successor.every(state => state.prefix === nextPrefix));
        if (!seen.has(nextPrefix)) { seen.add(nextPrefix); queue.push(successor); }
      }
      prefixes++;
    }
    assert.deepEqual([...seen].sort(), Object.keys(fixture.prefixes).sort(), fixture.smiles);
    assert.throws(() => decoder.select(decoder.initial(), 'unavailable'), /selected token.*unavailable/);
    if (fixture.smiles === 'CCO') {
      const carbon = decoder.select(decoder.initial(), 'C');
      assert.equal(carbon.length, 2, 'Both carbon roots must survive');
      assert.deepEqual([...decoder.choices(carbon).keys()], ['(', 'C']);
    }
    for (let seed = 0; seed < 8; seed++) {
      const trace = rdkitTraversal(graph, seed);
      assert.ok(fixture.prefixes[trace.at(-1).prefix]?.terminal, `RDKit port seed ${seed}, ${fixture.smiles}`);
      for (const frame of trace) {
        assert.ok(fixture.prefixes[frame.prefix], `Invalid RDKit prefix ${frame.prefix}`);
      }
    }
    console.log(`${fixture.smiles}: ${seen.size} prefixes match Python; 8 RDKit walks accepted`);
  }
  console.log(`${prefixes} prefixes checked against grimace-py.`);
});
