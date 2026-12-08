/* Atom/bond spelling ported from grimace-py's prepared_graph.py at
 * c1e78470fdd8a9fdf3a7af998e96f9b5f350ddd2 (PolyForm Noncommercial).
 * https://polyformproject.org/licenses/noncommercial/1.0.0
 */
(() => {
  const nonmetals = new Set([0, 1, 2, 5, 6, 7, 8, 9, 10, 14, 15, 16, 17, 18, 33, 34, 35, 36, 52, 53, 54, 85, 86]);
  const organic = new Set(['*', 'B', 'C', 'N', 'O', 'P', 'S', 'F', 'Cl', 'Br', 'I']);
  const aromaticBare = new Set(['b', 'c', 'n', 'o', 'p', 's']);

  function prepareGraph(data, molBlock) {
    const molecule = data.molecules[0], lines = molBlock.split(/\r?\n/);
    const v3000 = molBlock.includes('V3000');
    const atomLines = v3000
      ? lines.slice(lines.findIndex(line => line.includes('BEGIN ATOM')) + 1, lines.findIndex(line => line.includes('END ATOM')))
      : lines.slice(4, 4 + molecule.atoms.length);
    const representation = molecule.extensions.find(extension => extension.name === 'rdkitRepresentation');
    const aromaticAtoms = new Set(representation.aromaticAtoms || []);
    const aromaticBonds = new Set(representation.aromaticBonds || []);
    const atoms = molecule.atoms.map((value, id) => {
      const atom = { ...data.defaults.atom, ...value };
      const line = atomLines[id], fields = v3000 ? line.trim().split(/\s+/) : null;
      const symbol = atom.z === 0 ? '*' : v3000 ? fields[3] : line.slice(31, 34).trim();
      const map = Number(v3000 ? fields[7] : line.slice(60, 63).trim());
      return { id, ...atom, symbol: aromaticAtoms.has(id) ? symbol.toLowerCase() : symbol, map };
    });
    const adjacency = atoms.map(() => []);
    const bonds = molecule.bonds.map((value, id) => {
      const bond = { ...data.defaults.bond, ...value };
      const [begin, end] = bond.atoms;
      const aromatic = aromaticBonds.has(id);
      let token, reverse;
      if (aromatic) token = '';
      else if (bond.bo === 1) token = aromaticAtoms.has(begin) && aromaticAtoms.has(end) ? '-' : '';
      else if (bond.bo === 2) token = '=';
      else if (bond.bo === 3) token = '#';
      else if (bond.bo === 17) { token = '->'; reverse = '<-'; }
      else throw new Error(`Cannot prepare the walkthrough: RDKit bond type ${bond.bo} is unsupported.`);
      adjacency[begin].push({ atom: end, bond: id, token });
      adjacency[end].push({ atom: begin, bond: id, token: reverse || token });
      return { id, begin, end, token };
    });
    for (const atom of atoms) {
      const metalNeighbor = adjacency[atom.id].some(edge => !nonmetals.has(atoms[edge.atom].z));
      const bare = organic.has(atom.symbol) || (aromaticBare.has(atom.symbol) &&
        (!atom.impHs || atom.symbol === 'b' || atom.symbol === 'c'));
      if (bare && !metalNeighbor && !atom.chg && !atom.nRad && !atom.map) atom.token = atom.symbol;
      else {
        const hydrogen = atom.impHs ? `H${atom.impHs === 1 ? '' : atom.impHs}` : '';
        const charge = atom.chg ? `${atom.chg > 0 ? '+' : '-'}${Math.abs(atom.chg) === 1 ? '' : Math.abs(atom.chg)}` : '';
        atom.token = `[${atom.symbol}${hydrogen}${charge}${atom.map ? `:${atom.map}` : ''}]`;
      }
    }
    const components = [], seen = new Set();
    for (const atom of atoms) {
      if (seen.has(atom.id)) continue;
      const component = [atom.id];
      seen.add(atom.id);
      for (let i = 0; i < component.length; i++) {
        for (const edge of adjacency[component[i]]) {
          if (seen.has(edge.atom)) continue;
          seen.add(edge.atom);
          component.push(edge.atom);
        }
      }
      components.push(component.sort((a, b) => a - b));
    }
    return { atoms, bonds, adjacency, components };
  }

  globalThis.SmilesWalkthrough = { prepareGraph };
})();
