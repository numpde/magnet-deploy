/* Non-stereo walker ported from grimace-py's connected_nonstereo.py
 * at c1e78470fdd8a9fdf3a7af998e96f9b5f350ddd2 (PolyForm Noncommercial).
 * https://polyformproject.org/licenses/noncommercial/1.0.0
 * Each frontier retains every atom-identified successor for the selected text.
 */
(() => {
  const ringText = label => label < 10 ? String(label) : label < 100 ? `%${label}` : `%(${label})`;

  function* permutations(items) {
    if (!items.length) { yield []; return; }
    for (let i = 0; i < items.length; i++) {
      for (const rest of permutations(items.filter((_, j) => i !== j))) yield [items[i], ...rest];
    }
  }

  function* product(groups, selected = []) {
    if (!groups.length) { yield selected; return; }
    for (const atom of groups[0]) yield* product(groups.slice(1), [...selected, atom]);
  }

  function neighborGroups(graph, atom, visited) {
    const remaining = new Set(graph.adjacency[atom].map(edge => edge.atom).filter(id => !visited.has(id)));
    const groups = [];
    while (remaining.size) {
      const queue = [Math.min(...remaining)], seen = new Set(queue), group = [];
      for (let i = 0; i < queue.length; i++) {
        const current = queue[i];
        if (remaining.delete(current)) group.push(current);
        for (const edge of graph.adjacency[current]) {
          if (visited.has(edge.atom) || seen.has(edge.atom)) continue;
          seen.add(edge.atom);
          queue.push(edge.atom);
        }
      }
      groups.push(group.sort((a, b) => a - b));
    }
    return groups;
  }

  function normalize(state) {
    while (state.stack.length) {
      const action = state.stack.at(-1);
      if (action.type !== 'after' || action.rings || action.groups.length) break;
      state.stack.pop();
    }
    return state;
  }

  function emit(state, text, event) {
    state.prefix += text;
    state.event = { ...event, text };
    if (event.atom !== undefined) state.active = event.atom;
    if (event.kind === 'ring-open') state.openRings.add(event.bond);
    if (event.kind === 'ring-close') {
      state.openRings.delete(event.bond);
      state.traversed.add(event.bond);
    }
  }

  function enter(graph, state, action) {
    state.visited.add(action.atom);
    if (action.bond !== undefined) state.traversed.add(action.bond);
    const closures = state.pending.get(action.atom) || [];
    state.pending.delete(action.atom);
    const groups = neighborGroups(graph, action.atom, state.visited);
    const openings = groups.reduce((n, group) => n + group.length - 1, 0);
    state.stack.push({ type: 'after', atom: action.atom, closures, groups, rings: closures.length + openings });
  }

  function pushChildren(graph, stack, parent, children, firstOpenConsumed = false) {
    const actions = [];
    children.forEach((atom, index) => {
      const edge = graph.adjacency[parent].find(candidate => candidate.atom === atom);
      const branch = index < children.length - 1;
      if (branch && !(firstOpenConsumed && index === 0)) {
        actions.push({ type: 'emit', text: '(', kind: 'branch-open', atom: parent });
      }
      if (edge.token) actions.push({ type: 'emit', text: edge.token, kind: 'bond', atom: parent, bond: edge.bond });
      actions.push({ type: 'enter', atom, bond: edge.bond });
      if (branch) actions.push({ type: 'emit', text: ')', kind: 'branch-close', atom: parent });
    });
    stack.push(...actions.reverse());
  }

  function ringPlan(graph, state, action, order, children) {
    const emissions = [], freed = [];
    for (const ring of order) {
      if (ring.kind === 'close') {
        const closure = action.closures[ring.index];
        if (closure.token) emissions.push({ text: closure.token, kind: 'bond', atom: action.atom, bond: closure.bond });
        emissions.push({ text: ringText(closure.label), kind: 'ring-close', atom: action.atom, bond: closure.bond });
        freed.push(closure.label);
      } else {
        const label = state.free.length ? state.free.shift() : state.nextLabel++;
        const edge = graph.adjacency[action.atom].find(candidate => candidate.atom === ring.atom);
        const pending = state.pending.get(ring.atom) || [];
        pending.push({ label, token: edge.token, bond: edge.bond });
        pending.sort((a, b) => a.label - b.label);
        state.pending.set(ring.atom, pending);
        emissions.push({ text: ringText(label), kind: 'ring-open', atom: action.atom, bond: edge.bond });
      }
    }
    state.free.push(...freed);
    state.free.sort((a, b) => a - b);
    pushChildren(graph, state.stack, action.atom, children);
    const first = emissions.shift();
    state.stack.push(...emissions.reverse().map(event => ({ type: 'emit', ...event })));
    emit(state, first.text, first);
  }

  function successors(graph, original) {
    const state = normalize(structuredClone(original));
    const action = state.stack.pop();
    if (!action) {
      const component = state.component + 1;
      if (component === graph.components.length) return [];
      return graph.components[component].map(atom => {
        const next = structuredClone(state);
        next.component = component;
        next.stack.push({ type: 'enter', atom });
        emit(next, '.', { kind: 'component', atom });
        return next;
      });
    }
    if (action.type === 'emit') {
      emit(state, action.text, action);
      return [normalize(state)];
    }
    if (action.type === 'enter') {
      enter(graph, state, action);
      emit(state, graph.atoms[action.atom].token, { kind: 'atom', atom: action.atom, bond: action.bond });
      return [normalize(state)];
    }
    if (action.rings) {
      const result = [];
      for (const children of product(action.groups)) {
        const childSet = new Set(children);
        const rings = action.closures.map((_, index) => ({ kind: 'close', index }));
        for (const group of action.groups) {
          for (const atom of group) if (!childSet.has(atom)) rings.push({ kind: 'open', atom });
        }
        for (const order of permutations(rings)) {
          for (const childOrder of permutations(children)) {
            const next = structuredClone(state);
            ringPlan(graph, next, action, order, childOrder);
            result.push(normalize(next));
          }
        }
      }
      return result;
    }
    if (action.groups.length === 1 && action.groups[0].length === 1) {
      const atom = action.groups[0][0];
      const edge = graph.adjacency[action.atom].find(candidate => candidate.atom === atom);
      if (edge.token) {
        state.stack.push({ type: 'enter', atom, bond: edge.bond });
        emit(state, edge.token, { kind: 'bond', atom: action.atom, bond: edge.bond });
      } else {
        enter(graph, state, { atom, bond: edge.bond });
        emit(state, graph.atoms[atom].token, { kind: 'atom', atom, bond: edge.bond });
      }
      return [normalize(state)];
    }
    return [...permutations(action.groups.map(group => group[0]))].map(children => {
      const next = structuredClone(state);
      pushChildren(graph, next.stack, action.atom, children, true);
      emit(next, '(', { kind: 'branch-open', atom: action.atom });
      return normalize(next);
    });
  }

  class GrimaceDecoder {
    constructor(graph) { this.graph = graph; }

    initial() {
      return this.graph.components[0].map(atom => ({
        prefix: '', component: 0, visited: new Set(), traversed: new Set(), openRings: new Set(),
        pending: new Map(), free: [], nextLabel: 1, stack: [{ type: 'enter', atom }],
        active: atom, event: { kind: 'root', atom, text: '' },
      }));
    }

    choices(frontier) {
      const choices = new Map();
      for (const [parentIndex, state] of frontier.entries()) {
        for (const next of successors(this.graph, state)) {
          next.parentIndex = parentIndex;
          const text = next.event.text;
          if (!choices.has(text)) choices.set(text, []);
          choices.get(text).push(next);
        }
      }
      return new Map([...choices].sort(([a], [b]) => a < b ? -1 : a > b ? 1 : 0));
    }

    select(frontier, text) {
      const next = this.choices(frontier).get(text);
      if (!next) throw new Error('Cannot advance GRIMACE: the selected token is unavailable at this prefix.');
      return next;
    }

    isTerminal(frontier) {
      return frontier.every(state => !state.stack.length && state.component === this.graph.components.length - 1);
    }
  }

  globalThis.GrimaceDecoder = GrimaceDecoder;
})();
