/* Random traversal port from kemukle/do_random.html at
 * 37610dd38709df402128592eab15f7081fff2537, originally ported from RDKit Canon.cpp.
 * Atom/bond spellings come from the shared prepared non-stereo graph.
 */
/*
BSD 3-Clause License

Copyright (c) 2006-2015, Rational Discovery LLC, Greg Landrum, and Julie Penzotti and others
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.

2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

3. Neither the name of the copyright holder nor the names of its
   contributors may be used to endorse or promote products derived from
   this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
*/
(() => {
  function seededRandom(seed) {
    let state = seed >>> 0;
    return () => {
      state = (state + 0x6D2B79F5) >>> 0;
      let value = Math.imul(state ^ (state >>> 15), state | 1);
      value ^= value + Math.imul(value ^ (value >>> 7), value | 61);
      return ((value ^ (value >>> 14)) >>> 0) / 2 ** 32;
    };
  }

  function rdkitTraversal(graph, seed = 4) {
    const random = seededRandom(seed), trace = [];
    const closures = graph.atoms.map(() => []);
    const colors = graph.atoms.map(() => 0);
    let phase = 1, prefix = '', active = null;
    const visited = new Set(), finished = new Set(), traversed = new Set(), openRings = new Set(), stack = [];
    const discoveryTree = new Set();

    function record(kind, atom, bond, text = '') {
      active = atom;
      prefix += text;
      trace.push({
        phase, prefix, active, visited: new Set(visited), finished: new Set(finished),
        traversed: new Set(traversed), openRings: new Set(openRings), stack: [...stack],
        discoveryTree: new Set(discoveryTree),
        event: { kind, atom, bond, text },
      });
    }

    const ranked = edges => edges.map(edge => ({ edge, rank: Math.floor(random() * 2 ** 32) % 2 ** 31 }))
      .sort((a, b) => a.rank - b.rank).map(item => item.edge);

    function findCycles(atom, incoming = -1) {
      colors[atom] = 1;
      visited.add(atom);
      stack.push(atom);
      record('visit', atom);
      const edges = ranked(graph.adjacency[atom].filter(edge => edge.bond !== incoming));
      record('neighbors', atom);
      for (const edge of edges) {
        if (colors[edge.atom] === 0) {
          traversed.add(edge.bond);
          discoveryTree.add(edge.bond);
          record('traverse', edge.atom, edge.bond);
          findCycles(edge.atom, edge.bond);
          record('backtrack', atom, edge.bond);
        } else if (colors[edge.atom] === 1) {
          closures[atom].push(edge.bond);
          closures[edge.atom].push(edge.bond);
          record('cycle', atom, edge.bond);
        }
      }
      colors[atom] = 2;
      finished.add(atom);
      stack.pop();
      record('finish', atom);
    }

    const labels = new Map(), usedLabels = new Set();
    const ringText = label => label < 10 ? String(label) : label < 100 ? `%${label}` : `%(${label})`;

    function build(atom, incoming = -1) {
      colors[atom] = 1;
      visited.add(atom);
      stack.push(atom);
      record('atom', atom, incoming < 0 ? undefined : incoming, graph.atoms[atom].token);
      const seen = new Set([atom]), freed = [];
      for (const bond of closures[atom]) {
        const edge = graph.adjacency[atom].find(candidate => candidate.bond === bond);
        seen.add(edge.atom);
        if (labels.has(bond)) {
          const label = labels.get(bond);
          if (edge.token) record('bond', atom, bond, edge.token);
          openRings.delete(bond);
          traversed.add(bond);
          record('ring-close', atom, bond, ringText(label));
          freed.push(label);
        } else {
          let label = 1;
          while (usedLabels.has(label)) label++;
          labels.set(bond, label);
          usedLabels.add(label);
          openRings.add(bond);
          record('ring-open', atom, bond, ringText(label));
        }
      }
      freed.forEach(label => usedLabels.delete(label));
      const edges = ranked(graph.adjacency[atom].filter(edge =>
        edge.bond !== incoming && colors[edge.atom] === 0 && !seen.has(edge.atom)
      ));
      record('neighbors', atom);
      edges.forEach((edge, index) => {
        if (colors[edge.atom] !== 0) return;
        const branch = index < edges.length - 1;
        if (branch) record('branch-open', atom, edge.bond, '(');
        traversed.add(edge.bond);
        record('traverse', atom, edge.bond, edge.token);
        build(edge.atom, edge.bond);
        record('backtrack', atom, edge.bond);
        if (branch) record('branch-close', atom, edge.bond, ')');
      });
      colors[atom] = 2;
      finished.add(atom);
      stack.pop();
      record('finish', atom);
    }

    // Complete cycle discovery before writing, retaining one root per component.
    const roots = graph.components.map(component => component[Math.floor(random() * 2 ** 32) % component.length]);
    record('start', roots[0]);
    roots.forEach(atom => findCycles(atom));
    phase = 2;
    colors.fill(0);
    visited.clear(); finished.clear(); traversed.clear();
    roots.forEach((atom, index) => {
      if (index) record('component', atom, undefined, '.');
      build(atom);
    });
    return trace;
  }

  globalThis.rdkitTraversal = rdkitTraversal;
})();
