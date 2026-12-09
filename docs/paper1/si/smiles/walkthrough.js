/* Atom/bond spelling ported from grimace-py's prepared_graph.py at
 * c1e78470fdd8a9fdf3a7af998e96f9b5f350ddd2 (PolyForm Noncommercial).
 * https://polyformproject.org/licenses/noncommercial/1.0.0
 */
(() => {
  class PreparationError extends Error {}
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
      const x = Number(v3000 ? fields[4] : line.slice(0, 10));
      const y = Number(v3000 ? fields[5] : line.slice(10, 20));
      return { id, ...atom, symbol: aromaticAtoms.has(id) ? symbol.toLowerCase() : symbol, map, x, y };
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
      else throw new PreparationError(`Cannot prepare the molecule: RDKit bond type ${bond.bo} is unsupported.`);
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

  function readFrame(engine, frontier, stateIndex = 0) {
    return { frontier, choices: engine.choices(frontier), stage: 0, selected: null, stateIndex, switchedFrom: null };
  }

  function startFrame(engine) {
    return { ...readFrame(engine, engine.initial()), stage: -1 };
  }

  function selectFrame(frame, text) {
    const successors = frame.choices.get(text);
    const stateIndex = successors.some(state => state.parentIndex === frame.stateIndex)
      ? frame.stateIndex : successors[0].parentIndex;
    return { ...frame, stage: 1, selected: text, stateIndex,
      switchedFrom: stateIndex === frame.stateIndex ? null : frame.stateIndex };
  }

  function advanceFrame(frame) {
    const frontier = frame.choices.get(frame.selected);
    return { ...frame, stage: 2, frontier,
      stateIndex: frontier.findIndex(state => state.parentIndex === frame.stateIndex), switchedFrom: null };
  }

  function followFrame(frame, recorded) {
    if (recorded.stage === 0 || recorded.stage === 3) return { ...recorded, stateIndex: frame.stateIndex, switchedFrom: null };
    if (recorded.stage === 1) return selectFrame(frame, recorded.selected);
    return advanceFrame(frame);
  }

  function precedingFrame(frame, recorded) {
    const stateIndex = frame.frontier === recorded.frontier ? frame.stateIndex
      : frame.frontier[frame.stateIndex].parentIndex;
    const previous = { ...recorded, stateIndex, switchedFrom: null };
    return previous.stage === 1 ? selectFrame(previous, previous.selected) : previous;
  }

  function completeWalk(engine, first) {
    const history = [first];
    let frame = first;
    while (frame.stage !== 2 || !engine.isTerminal(frame.frontier)) {
      if (frame.stage === 0) {
        const texts = [...frame.choices.keys()];
        frame = selectFrame(frame, texts[Math.floor(Math.random() * texts.length)]);
      } else if (frame.stage === 1) frame = advanceFrame(frame);
      else frame = readFrame(engine, frame.frontier, frame.stateIndex);
      history.push(frame);
    }
    history.push({ ...frame, stage: 3 });
    return history;
  }

  function traversalStates(frame) {
    const tokens = frame.frontier.map(() => []);
    if (frame.stage === 0 || frame.stage === 1) {
      for (const [text, successors] of frame.choices) {
        for (const parent of new Set(successors.map(state => state.parentIndex))) tokens[parent].push(text);
      }
    }
    return frame.frontier.map((state, index) => ({
      state, index, tokens: tokens[index],
      retained: frame.stage !== 1 || tokens[index].includes(frame.selected),
    }));
  }

  function pendingBranchAtoms(graph, state) {
    if (state.event.kind !== 'branch-open') return [];
    const childBonds = new Set(graph.adjacency[state.event.atom].map(edge => edge.bond));
    return [...state.stack].reverse()
      .filter(action => action.type === 'enter' && childBonds.has(action.bond))
      .map(action => action.atom);
  }

  globalThis.SmilesWalkthrough = { prepareGraph, startFrame, readFrame, selectFrame, advanceFrame, followFrame, precedingFrame, completeWalk, traversalStates, pendingBranchAtoms };
  function mount() {
    const panel = document.getElementById('smiles-walkthrough');
    if (!panel) return;
    const moleculeSelect = document.getElementById('walk-molecule');
    const toggle = document.getElementById('walk-algorithm');
    const viewToggle = document.getElementById('walk-view');
    const drawing = document.getElementById('walk-drawing');
    const prefix = document.getElementById('walk-prefix');
    const previous = document.getElementById('walk-previous');
    const next = document.getElementById('walk-next');
    const play = document.getElementById('walk-play');
    const restart = document.getElementById('walk-restart');
    const timeline = document.getElementById('walk-timeline');
    const progress = document.getElementById('walk-progress');
    const eventLabel = document.getElementById('walk-event');
    const stateControl = document.getElementById('walk-state-control');
    const stateSelect = document.getElementById('walk-state');
    const stateCount = document.getElementById('walk-state-count');
    const choiceArea = document.getElementById('walk-choices');
    const choicesLabel = document.getElementById('walk-choices-label');
    const listing = document.getElementById('walk-listing');
    const operations = document.getElementById('walk-operations');
    const status = document.getElementById('walk-status');
    const retry = document.getElementById('walk-retry');
    const fallback = document.getElementById('ethanol-fallback');
    const labels = {
      root: 'Starting atom', start: 'Start', visit: 'Visit atom', neighbors: 'Neighbor order',
      traverse: 'Follow bond', backtrack: 'Backtrack', finish: 'Finish atom', cycle: 'Ring closure bond',
      atom: 'Write atom', bond: 'Write bond', 'ring-open': 'Open ring', 'ring-close': 'Close ring',
      'branch-open': 'Open branch', 'branch-close': 'Close branch', component: 'Next component',
    };
    let rdkit = null, molecule = null, graph = null, decoder = null, drawingScale = null;
    let displayedMolecule = null, retryAction = null;
    let mode = 'grimace', sessions = null, timer = null, showDecoderState = true;

    function pause() {
      clearInterval(timer);
      timer = null;
      play.textContent = 'Play';
    }

    function showFailure(message, action) {
      status.textContent = message;
      retryAction = action;
      retry.hidden = false;
    }

    function clearFailure() {
      status.textContent = '';
      retryAction = null;
      retry.hidden = true;
    }

    function session() { return sessions[mode]; }
    function current() { const view = session(); return view.history[view.position]; }
    function terminal(frame) {
      return mode === 'rdkit' ? session().position === session().history.length - 1
        : frame.stage === 3;
    }

    function newSessions(nextGraph, nextDecoder) {
      return {
        grimace: { history: completeWalk(nextDecoder, startFrame(nextDecoder)), position: 0 },
        rdkit: { history: rdkitTraversal(nextGraph), position: 0 },
      };
    }

    function append(frame) {
      const view = session();
      view.history.splice(view.position + 1, Infinity, ...completeWalk(decoder, frame));
      view.position++;
      render();
    }

    function selectToken(text) {
      pause();
      const frame = current();
      if (frame.stage === 1 && frame.selected === text) return;
      append(selectFrame(frame, text));
    }

    function advance() {
      const view = session(), frame = current();
      if (mode === 'grimace') view.history[view.position + 1] = followFrame(frame, view.history[view.position + 1]);
      view.position++;
      render();
      if (terminal(current())) pause();
    }

    function svgForState(drawingMolecule, preparedGraph, state, algorithm, viewport, highlightCurrent, pendingAtom) {
      const atomColors = {}, bondColors = {};
      for (const atom of preparedGraph.atoms) {
        atomColors[atom.id] = algorithm === 'rdkit'
          ? state.finished.has(atom.id) ? [0.22, 0.25, 0.32]
            : state.visited.has(atom.id) ? [0.96, 0.62, 0.04] : [0.90, 0.90, 0.90]
          : state.visited.has(atom.id) ? [0.58, 0.67, 0.76] : [0.91, 0.93, 0.95];
      }
      // A constant highlight footprint keeps MolDraw's transform stable between frames.
      for (const bond of preparedGraph.bonds) bondColors[bond.id] = [0.35, 0.40, 0.45];
      if (algorithm === 'rdkit') {
        function colorBonds(bonds, base, darken) {
          [...bonds].forEach((bond, index) => {
            const factor = bonds.size > 1 ? 1 - darken * index / (bonds.size - 1) : 1;
            bondColors[bond] = base.map(channel => channel * factor);
          });
        }
        colorBonds(state.discoveryTree, [0.06, 0.73, 0.50], 0.14);
        if (state.phase === 2) colorBonds(state.traversed, [0.23, 0.51, 0.96], 0.18);
        const { kind, atom, bond } = state.event;
        if (kind === 'cycle' || kind === 'ring-close') {
          const edge = preparedGraph.bonds[bond];
          atomColors[edge.begin === atom ? edge.end : edge.begin] = [1, 0, 0];
          bondColors[bond] = [1, 0, 0];
        } else if (kind === 'ring-open') atomColors[atom] = [1, 0, 0];
      } else {
        if (highlightCurrent && pendingAtom !== undefined) atomColors[pendingAtom] = [0.78, 0.68, 0.90];
        if (highlightCurrent && state.active !== null) atomColors[state.active] = [1, 0.72, 0.28];
        for (const bond of state.traversed) bondColors[bond] = [0.13, 0.36, 0.55];
        for (const bond of state.openRings) bondColors[bond] = [0.86, 0.21, 0.21];
        if (highlightCurrent && state.event.bond !== undefined) bondColors[state.event.bond] = state.event.kind.includes('ring')
          ? [0.86, 0.21, 0.21] : [1, 0.62, 0.12];
      }
      return drawingMolecule.get_svg_with_highlights(JSON.stringify({
        width: viewport.width, height: viewport.height, atoms: preparedGraph.atoms.map(atom => atom.id),
        bonds: Object.keys(bondColors).map(Number), highlightAtomColors: atomColors,
        highlightBondColors: bondColors, continuousHighlight: false, addAtomIndices: true,
        minFontSize: 18, maxFontSize: 36, fixedScale: viewport.scale, highlightBondWidthMultiplier: 8,
      }));
    }

    function drawingForFrame(drawingMolecule, preparedGraph, frame, algorithm, scale) {
      const content = document.createElement('div');
      const highlight = frame.stage >= 0 && frame.stage <= 2;
      if (algorithm !== 'grimace' || !showDecoderState) {
        content.className = 'single-traversal';
        const state = algorithm === 'grimace' ? frame.frontier[frame.stateIndex] : frame;
        content.innerHTML = svgForState(drawingMolecule, preparedGraph, state, algorithm,
          { width: 720, height: 360, scale }, highlight);
        return content;
      }
      content.className = 'traversal-states';
      content.tabIndex = 0;
      content.setAttribute('role', 'region');
      content.setAttribute('aria-label', 'Traversal states');
      for (const entry of traversalStates(frame)) {
        const branchOrder = pendingBranchAtoms(preparedGraph, entry.state);
        const card = document.createElement('figure');
        card.className = 'traversal-state';
        card.classList.toggle('excluded', !entry.retained);
        const caption = document.createElement('figcaption');
        caption.textContent = `Traversal state ${entry.index + 1}`;
        if (frame.stage === 2) caption.textContent += ` ← ${entry.state.parentIndex + 1}`;
        const image = document.createElement('div');
        image.setAttribute('role', 'img');
        image.setAttribute('aria-label', `${caption.textContent}; ${entry.retained ? 'retained' : 'excluded'}`);
        if (branchOrder.length) image.setAttribute('aria-label', `${image.getAttribute('aria-label')}; pending branch atoms ${branchOrder.join(', ')}`);
        image.innerHTML = svgForState(drawingMolecule, preparedGraph, entry.state, algorithm,
          { width: 360, height: 240, scale: -1 }, highlight, branchOrder[0]);
        const support = document.createElement('p');
        support.textContent = !entry.retained ? 'Excluded'
          : entry.tokens.length ? `Next: ${entry.tokens.join(', ')}`
          : branchOrder.length ? `Branch order: ${branchOrder.join(' → ')}`
          : frame.stage === 2 ? labels[entry.state.event.kind] : '';
        card.append(caption, image, support);
        content.append(card);
      }
      return content;
    }

    function render(preparedDrawing) {
      const view = session(), frame = current(), grimace = mode === 'grimace';
      const choosing = grimace && (frame.stage === 0 || frame.stage === 1);
      const frontier = grimace ? frame.frontier : [frame];
      const stateIndex = grimace ? frame.stateIndex : 0;
      const state = frontier[stateIndex];
      prefix.textContent = state.prefix || '(empty)';
      toggle.dataset.side = grimace ? '1' : '0';
      toggle.setAttribute('aria-label', `Switch to ${grimace ? 'RDKit' : 'GRIMACE'}`);
      viewToggle.style.visibility = grimace ? 'visible' : 'hidden';
      viewToggle.dataset.side = showDecoderState ? '1' : '0';
      viewToggle.setAttribute('aria-label', `Switch to ${showDecoderState ? 'traversal state' : 'decoder state'} view`);
      previous.disabled = view.position === 0;
      next.disabled = terminal(frame);
      play.disabled = next.disabled;
      timeline.max = view.history.length - 1;
      timeline.value = view.position;
      timeline.disabled = view.history.length === 1;
      progress.textContent = `Step ${view.position}`;
      stateControl.hidden = !grimace || showDecoderState;
      stateCount.hidden = !grimace || !showDecoderState;
      stateCount.textContent = `${frontier.length} traversal state${frontier.length === 1 ? '' : 's'}`;
      stateSelect.disabled = !grimace || frontier.length === 1;
      if (stateSelect.options.length !== frontier.length) {
        stateSelect.replaceChildren(...frontier.map((_, i) => new Option(`${i + 1} / ${frontier.length}`, i)));
      }
      for (const option of stateSelect.options) {
        option.disabled = grimace && frame.stage === 1 &&
          !frame.choices.get(frame.selected).some(successor => successor.parentIndex === Number(option.value));
      }
      stateSelect.value = stateIndex;
      operations.hidden = !grimace;
      listing.querySelectorAll('[data-operation]').forEach(line => {
        line.classList.toggle('active', grimace && !terminal(frame) && Number(line.dataset.operation) === frame.stage);
      });
      choicesLabel.style.visibility = choosing ? 'visible' : 'hidden';
      choiceArea.style.visibility = choosing ? 'visible' : 'hidden';
      if (grimace) {
        const texts = [...frame.choices.keys()];
        if (texts.length !== choiceArea.children.length || texts.some((text, index) => text !== choiceArea.children[index].textContent)) {
          choiceArea.replaceChildren();
          for (const text of texts) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'token';
            button.textContent = text;
            choiceArea.append(button);
          }
        }
        for (const button of choiceArea.children) {
          button.classList.toggle('selected', frame.selected === button.textContent);
          button.disabled = !choosing;
        }
      }
      eventLabel.textContent = grimace
        ? { '-1': 'Start', 0: 'Read choices', 1: `Select ${frame.selected}`,
          2: showDecoderState ? 'Advance decoder' : labels[state.event.kind], 3: 'Complete' }[frame.stage]
        : `${state.phase === 1 ? 'Ring discovery' : 'SMILES writing'} · ${labels[state.event.kind]}`;
      if (grimace && frame.switchedFrom !== null) {
        if (!showDecoderState) eventLabel.textContent += ` · Traversal state ${frame.switchedFrom + 1} → ${stateIndex + 1}`;
      }
      timeline.setAttribute('aria-valuetext', `Step ${view.position}: ${eventLabel.textContent}`);
      drawing.setAttribute('aria-label', `${moleculeSelect.selectedOptions[0].textContent}: ${eventLabel.textContent}; prefix ${state.prefix || 'empty'}`);
      drawing.setAttribute('role', grimace && showDecoderState ? 'group' : 'img');
      try {
        const scrollTop = drawing.firstElementChild?.scrollTop || 0;
        const focused = document.activeElement === drawing.firstElementChild;
        const content = preparedDrawing || drawingForFrame(molecule, graph, frame, mode, drawingScale);
        drawing.replaceChildren(content);
        content.scrollTop = scrollTop;
        if (focused && content.tabIndex === 0) content.focus({ preventScroll: true });
        clearFailure();
      } catch {
        pause();
        drawing.replaceChildren();
        showFailure('Cannot draw this walkthrough step: RDKit.js could not render the molecular state.', () => render());
      }
    }

    function prepareMolecule(value) {
      const original = rdkit.get_mol(value);
      if (!original) throw new PreparationError('Cannot prepare the molecule: RDKit could not parse its SMILES.');
      let nextMolecule;
      try {
        const nonstereo = original.get_smiles(JSON.stringify({ doIsomericSmiles: false, canonical: false }));
        nextMolecule = rdkit.get_mol(nonstereo);
      } finally { original.delete(); }
      if (!nextMolecule) throw new PreparationError('Cannot prepare the molecule: RDKit could not read its non-stereo SMILES.');
      try {
        nextMolecule.set_new_coords();
        const nextGraph = prepareGraph(JSON.parse(nextMolecule.get_json()), nextMolecule.get_molblock());
        const nextDecoder = new GrimaceDecoder(nextGraph);
        const nextSessions = newSessions(nextGraph, nextDecoder);
        const xs = nextGraph.atoms.map(atom => atom.x), ys = nextGraph.atoms.map(atom => atom.y);
        const scale = Math.min(0.2, 0.9 / (Math.max(...xs) - Math.min(...xs) + 1),
          0.45 / (Math.max(...ys) - Math.min(...ys) + 1));
        const frame = nextSessions[mode].history[0];
        const drawing = drawingForFrame(nextMolecule, nextGraph, frame, mode, scale);
        return { molecule: nextMolecule, graph: nextGraph, decoder: nextDecoder,
          sessions: nextSessions, scale, drawing };
      } catch (error) {
        nextMolecule.delete();
        throw error;
      }
    }

    function showMolecule(value) {
      pause();
      let prepared;
      try { prepared = prepareMolecule(value); }
      catch (error) {
        const name = [...moleculeSelect.options].find(option => option.value === value).textContent;
        const message = error instanceof PreparationError ? `${name}: ${error.message}`
          : `Cannot prepare ${name}: its initial molecular frame could not be built.`;
        if (displayedMolecule !== null) moleculeSelect.value = displayedMolecule;
        showFailure(message, () => showMolecule(value));
        return;
      }
      const previousMolecule = molecule;
      molecule = prepared.molecule;
      graph = prepared.graph;
      decoder = prepared.decoder;
      sessions = prepared.sessions;
      drawingScale = prepared.scale;
      if (previousMolecule) previousMolecule.delete();
      displayedMolecule = moleculeSelect.value = value;
      toggle.disabled = viewToggle.disabled = restart.disabled = false;
      render(prepared.drawing);
    }

    async function initialize() {
      observer.disconnect();
      panel.hidden = false;
      fallback.hidden = true;
      panel.setAttribute('aria-busy', 'true');
      clearFailure();
      status.textContent = 'Loading molecular renderer…';
      try {
        if (!rdkit) {
          const base = 'https://cdn.jsdelivr.net/npm/@rdkit/rdkit@2026.9.3/dist/';
          if (!globalThis.initRDKitModule) {
            await new Promise((resolve, reject) => {
              const script = document.createElement('script');
              script.src = `${base}RDKit_minimal.js`;
              script.crossOrigin = 'anonymous';
              script.integrity = 'sha384-A2aVw/9NJmIGkU0hL+6EGZxDfqOTb+jXBHRcms54z2ez3MwsgGng3kaS68KwVNfn';
              script.onload = resolve;
              script.onerror = reject;
              document.head.append(script);
            });
          }
          rdkit = await globalThis.initRDKitModule({ locateFile: file => base + file });
        }
      } catch {
        panel.setAttribute('aria-busy', 'false');
        showFailure('Cannot load the molecular renderer from jsDelivr.', initialize);
        return;
      }
      moleculeSelect.disabled = false;
      showMolecule(moleculeSelect.value);
      panel.setAttribute('aria-busy', 'false');
    }

    moleculeSelect.addEventListener('change', () => showMolecule(moleculeSelect.value));
    toggle.addEventListener('click', () => {
      pause();
      mode = mode === 'grimace' ? 'rdkit' : 'grimace';
      render();
    });
    viewToggle.addEventListener('click', () => {
      pause();
      showDecoderState = !showDecoderState;
      render();
    });
    choiceArea.addEventListener('click', event => {
      const button = event.target.closest('button');
      if (button) selectToken(button.textContent);
    });
    previous.addEventListener('click', () => {
      pause();
      const view = session();
      if (mode === 'grimace') view.history[view.position - 1] = precedingFrame(current(), view.history[view.position - 1]);
      view.position--;
      render();
    });
    next.addEventListener('click', () => { pause(); advance(); });
    play.addEventListener('click', () => {
      if (timer !== null) pause();
      else { play.textContent = 'Pause'; timer = setInterval(advance, 700); }
    });
    restart.addEventListener('click', () => {
      pause();
      sessions[mode] = mode === 'grimace'
        ? { history: completeWalk(decoder, startFrame(decoder)), position: 0 }
        : { history: rdkitTraversal(graph), position: 0 };
      render();
    });
    timeline.addEventListener('input', () => { pause(); session().position = Number(timeline.value); render(); });
    stateSelect.addEventListener('change', () => {
      pause();
      current().stateIndex = Number(stateSelect.value);
      current().switchedFrom = null;
      render();
    });
    retry.addEventListener('click', () => retryAction());
    document.addEventListener('visibilitychange', () => { if (document.hidden) pause(); });
    window.addEventListener('pagehide', event => {
      pause();
      if (!event.persisted && molecule) { molecule.delete(); molecule = null; }
    });
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) initialize();
    }, { rootMargin: '400px' });
    if (location.hash === '#grimace') initialize();
    else observer.observe(panel);
  }

  if (typeof document !== 'undefined') mount();

})();
