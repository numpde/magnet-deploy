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
    const acidBranchOrders = new Set();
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
      for (const state of frontier) {
        const order = SmilesWalkthrough.pendingBranchAtoms(graph, state);
        if (state.event.kind !== 'branch-open') assert.deepEqual(order, []);
        else {
          assert.ok(order.length >= 2, 'An open branch must retain its branch and following child');
          assert.equal(new Set(order).size, order.length);
          for (const atom of order) {
            assert.ok(!state.visited.has(atom), 'Pending children must remain unvisited');
            assert.ok(graph.adjacency[state.event.atom].some(edge => edge.atom === atom));
          }
          const edge = graph.adjacency[state.event.atom].find(edge => edge.atom === order[0]);
          assert.deepEqual([...decoder.choices([state]).keys()], [edge.token || graph.atoms[order[0]].token],
            'The first pending child must explain the next emitted token');
          if (fixture.smiles === 'CC(=O)Oc1ccccc1C(=O)O' && state.event.atom === 10 &&
              state.visited.has(9) && !state.visited.has(11) && !state.visited.has(12)) {
            acidBranchOrders.add(order.join(','));
          }
        }
      }
      assert.deepEqual(frontier, unchanged, 'Inspecting pending branches must not change traversal state');
      for (const successor of choices.values()) {
        const nextPrefix = successor[0].prefix;
        assert.ok(successor.every(state => state.prefix === nextPrefix));
        for (const state of successor) {
          const parent = frontier[state.parentIndex];
          assert.ok(parent, 'Every successor must identify its parent in the input frontier');
          assert.equal(parent.prefix + state.event.text, state.prefix);
          for (const atom of parent.visited) assert.ok(state.visited.has(atom), 'Visited atoms cannot move');
          for (const bond of parent.traversed) assert.ok(state.traversed.has(bond), 'Traversed bonds cannot move');
          const addedAtoms = [...state.visited].filter(atom => !parent.visited.has(atom));
          if (state.event.kind === 'atom') {
            assert.deepEqual(addedAtoms, [state.event.atom]);
            assert.equal(state.event.text, graph.atoms[state.event.atom].token);
            if (state.event.bond !== undefined) {
              const bond = graph.bonds[state.event.bond];
              const other = bond.begin === state.event.atom ? bond.end : bond.begin;
              assert.ok(bond.begin === state.event.atom || bond.end === state.event.atom);
              assert.ok(parent.visited.has(other), 'New atom must be bonded to a previously visited atom');
            }
          } else assert.deepEqual(addedAtoms, [], 'Non-atom tokens cannot visit a different atom');
          if (state.event.bond !== undefined) {
            const bond = graph.bonds[state.event.bond];
            assert.ok(bond.begin === state.event.atom || bond.end === state.event.atom);
          }
        }
        if (!seen.has(nextPrefix)) { seen.add(nextPrefix); queue.push(successor); }
      }
      prefixes++;
    }
    assert.deepEqual([...seen].sort(), Object.keys(fixture.prefixes).sort(), fixture.smiles);
    if (fixture.smiles === 'CC(=O)Oc1ccccc1C(=O)O') {
      assert.deepEqual([...acidBranchOrders].sort(), ['11,12', '12,11'],
        'The carboxyl branch alternatives must expose their opposite oxygen orders');
    }
    const { completeWalk, startFrame, readFrame, selectFrame } = SmilesWalkthrough;
    const start = startFrame(decoder);
    const history = completeWalk(decoder, start);
    assert.equal(history[0], start);
    assert.equal(start.stage, -1, 'The timeline must start before the first operation');
    assert.equal(history[1].stage, 0, 'Reading choices must follow the clear starting frame');
    assert.equal(history[1].frontier, start.frontier, 'Starting playback must retain the initial frontier');
    assert.ok(start.frontier.every(state => state.prefix === '' && state.visited.size === 0));
    assert.equal(history.at(-1).stage, 3);
    assert.ok(decoder.isTerminal(history.at(-1).frontier), 'The initial timeline must reach completion');
    assert.equal(history.at(-2).stage, 2, 'The final advance must precede clearing the highlights');
    assert.equal(history.at(-1).frontier, history.at(-2).frontier, 'Completion must retain the final molecular state');
    for (let i = 0; i < history.length - 2; i++) {
      assert.ok(!(history[i].stage === 2 && decoder.isTerminal(history[i].frontier)), 'Timeline must stop at completion');
      assert.equal(history[i + 1].stage, (history[i].stage + 1) % 3);
    }
    const { followFrame, precedingFrame } = SmilesWalkthrough;
    assert.equal(followFrame(start, history[1]).stage, 0);
    assert.equal(precedingFrame(history[1], start).stage, -1, 'Previous must restore the clear starting frame');
    const lastAdvance = history.at(-2), complete = history.at(-1);
    assert.equal(followFrame(lastAdvance, complete).stage, 3, 'Next must reach completion without advancing the decoder again');
    assert.equal(precedingFrame(complete, lastAdvance).stage, 2, 'Previous must restore the final advance');
    for (const text of start.choices.keys()) {
      const selected = selectFrame(history[1], text), branch = completeWalk(decoder, selected);
      assert.equal(branch[0], selected, 'Rebranching must retain the selected token frame');
      assert.ok(decoder.isTerminal(branch.at(-1).frontier), 'Each token branch must have a complete timeline');
      assert.ok(fixture.prefixes[branch.at(-1).frontier[0].prefix]?.terminal);
    }
    assert.throws(() => decoder.select(decoder.initial(), 'unavailable'), /selected token.*unavailable/);
    if (fixture.smiles === 'CCO') {
      const carbon = decoder.select(decoder.initial(), 'C');
      assert.equal(carbon.length, 2, 'Both carbon roots must survive');
      assert.deepEqual([...decoder.choices(carbon).keys()], ['(', 'C']);
      const { readFrame, selectFrame, advanceFrame, followFrame, precedingFrame, traversalStates } = SmilesWalkthrough;
      const read = readFrame(decoder, carbon, 1);
      const views = traversalStates(read);
      assert.deepEqual(views.map(view => view.tokens), [['C'], ['(']], 'Each traversal must expose its own next-token support');
      assert.equal(views[0].state, carbon[0]);
      assert.equal(views[1].state, carbon[1]);
      const select = selectFrame(read, '(');
      const pruning = traversalStates(select);
      assert.equal(pruning.length, 2, 'Selecting a token must keep excluded parents visible until advance');
      assert.deepEqual(pruning.map(view => view.retained), [false, true]);
      assert.equal(select.stateIndex, 1, 'Selection must keep the inspected witness when it supports the token');
      assert.equal(select.switchedFrom, null);
      const advanced = advanceFrame(select);
      assert.ok(traversalStates(advanced).every(view => view.retained && view.state.parentIndex === 1),
        'Advance must display every compatible successor from the retained central carbon');
      assert.equal(advanced.frontier[advanced.stateIndex].parentIndex, select.stateIndex);
      assert.equal(readFrame(decoder, advanced.frontier, advanced.stateIndex).stateIndex, advanced.stateIndex);
      const switchRoot = selectFrame(read, 'C');
      assert.equal(switchRoot.stateIndex, 0, 'A token may prune the inspected witness');
      assert.equal(switchRoot.switchedFrom, 1, 'A forced witness change must be explicit before advancing');
      const earlierSelection = precedingFrame(switchRoot, select);
      assert.equal(earlierSelection.stateIndex, 1, 'Previous selection must restore a parent supporting its token');
      assert.equal(advanceFrame(earlierSelection).frontier[0].parentIndex, 1);
      advanced.stateIndex = 1;
      const back = precedingFrame(advanced, select);
      assert.equal(back.stateIndex, advanced.frontier[1].parentIndex, 'Previous must follow the inspected child');
      assert.equal(precedingFrame(back, read).stateIndex, back.stateIndex);
      assert.equal(followFrame(advanced, readFrame(decoder, advanced.frontier)).stateIndex, 1,
        'Cached read-choices frames must retain the inspected witness');
      assert.equal(followFrame(read, selectFrame(readFrame(decoder, carbon), '(')).stateIndex, 1,
        'Cached selections must follow the currently inspected witness');
      const replayed = followFrame(back, advanced);
      assert.equal(replayed.frontier[replayed.stateIndex].parentIndex, back.stateIndex);
    }
    for (let seed = 0; seed < 8; seed++) {
      const trace = rdkitTraversal(graph, seed);
      assert.ok(fixture.prefixes[trace.at(-1).prefix]?.terminal, `RDKit port seed ${seed}, ${fixture.smiles}`);
      const tree = trace.findLast(frame => frame.phase === 1).discoveryTree;
      assert.equal(tree.size, graph.atoms.length - graph.components.length, 'Discovery must select a spanning forest');
      const connected = graph.atoms.map(atom => atom.id);
      function root(atom) { return connected[atom] === atom ? atom : root(connected[atom]); }
      for (const id of tree) {
        const bond = graph.bonds[id];
        assert.notEqual(root(bond.begin), root(bond.end), 'Discovery tree cannot contain a cycle');
        connected[root(bond.begin)] = root(bond.end);
      }
      for (const component of graph.components) assert.equal(new Set(component.map(root)).size, 1);
      for (const frame of trace) {
        assert.ok(fixture.prefixes[frame.prefix], `Invalid RDKit prefix ${frame.prefix}`);
        if (frame.phase === 2) assert.deepEqual(frame.discoveryTree, tree, 'Writing must retain the selected discovery tree');
      }
    }
    console.log(`${fixture.smiles}: ${seen.size} prefixes match Python; 8 RDKit walks accepted`);
  }
  console.log(`${prefixes} prefixes checked against grimace-py.`);
});
