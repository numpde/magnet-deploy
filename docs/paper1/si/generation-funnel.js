(() => {
  function summarize(data) {
    if (!data || typeof data.illustrative !== 'boolean' ||
        !data.sample || typeof data.sample.name !== 'string' ||
        typeof data.sample.formula !== 'string' || typeof data.sample.smiles !== 'string' ||
        !Array.isArray(data.attempts)) {
      throw new TypeError('Cannot display the generation funnel: its data needs sample name, formula and SMILES, an illustrative flag and a list of attempts.');
    }
    if ((!data.illustrative || data.source !== undefined) && (!data.source || typeof data.source.provider !== 'string' || !data.source.provider.trim() ||
        typeof data.source.path !== 'string' || !data.source.path.trim())) {
      throw new TypeError('Cannot identify the generation source: supply a provider name and a captured-result path.');
    }
    const attempts = data.attempts.map((attempt, index) => {
      if (!attempt || typeof attempt.smiles !== 'string') {
        throw new TypeError(`Cannot display attempt ${index + 1}: smiles must contain the generated output as text.`);
      }
      const invalidFlag = ['is_valid', 'is_sum_ok', 'is_match'].find(field => typeof attempt[field] !== 'boolean');
      if (invalidFlag) {
        throw new TypeError(`Cannot classify attempt ${index + 1}: ${invalidFlag} must be boolean true or false.`);
      }
      if (attempt.is_valid ? typeof attempt.canon_smiles !== 'string' || !attempt.canon_smiles : attempt.canon_smiles !== null) {
        throw new TypeError(`Cannot group attempt ${index + 1}: canon_smiles must name the molecular identity for a valid candidate and be null for an invalid output.`);
      }
      if ((attempt.is_sum_ok && !attempt.is_valid) || (attempt.is_match && !attempt.is_sum_ok)) {
        throw new TypeError(`Cannot classify attempt ${index + 1}: a reference match must pass the formula filter, and a formula match must be a valid candidate.`);
      }
      return { ...attempt, number: index + 1 };
    });
    for (const attempt of attempts) {
      if (attempt.variant_of === undefined) continue;
      if (!data.illustrative) {
        throw new TypeError(`Cannot label output ${attempt.number} as captured data: synthetic variants require illustrative to be true.`);
      }
      const origin = attempts[attempt.variant_of - 1];
      if (!Number.isInteger(attempt.variant_of) || attempt.variant_of < 1 || attempt.variant_of >= attempt.number ||
          origin.variant_of !== undefined || !origin.is_valid || origin.canon_smiles !== attempt.canon_smiles) {
        throw new TypeError(`Cannot trace output ${attempt.number}: variant_of must identify an earlier original output with the same molecular identity.`);
      }
    }
    const parsed = attempts.filter(attempt => attempt.is_valid);
    const formulaMatched = parsed.filter(attempt => attempt.is_sum_ok);
    const groups = new Map();
    for (const attempt of parsed) {
      const group = groups.get(attempt.canon_smiles);
      if (group && (group[0].is_sum_ok !== attempt.is_sum_ok || group[0].is_match !== attempt.is_match)) {
        throw new TypeError(`Cannot group attempt ${attempt.number}: attempts with the same molecular identity disagree about formula or reference matching.`);
      }
      if (group) group.push(attempt);
      else groups.set(attempt.canon_smiles, [attempt]);
    }
    const hypotheses = [...groups.values()].filter(group => group[0].is_sum_ok)
      .sort((a, b) => b.length - a.length);
    if (hypotheses.filter(group => group[0].is_match).length > 1) {
      throw new TypeError('Cannot compare the reference: matching attempts identify more than one distinct molecular hypothesis.');
    }
    return { ...data, attempts, parsed, formulaMatched, hypotheses,
      invalid: attempts.filter(attempt => !attempt.is_valid),
      formulaMismatch: parsed.filter(attempt => !attempt.is_sum_ok) };
  }

  globalThis.GenerationFunnel = { summarize };

  function mount() {
    const section = document.getElementById('generation');
    if (!section) return;
    const status = document.getElementById('funnel-status');
    const retry = document.getElementById('funnel-retry');
    let data;
    try {
      let blob;
      try { blob = JSON.parse(document.getElementById('generation-data').textContent); }
      catch (cause) {
        throw new SyntaxError('Cannot display the generation funnel: its embedded data is not valid JSON.', { cause });
      }
      data = summarize(blob);
    } catch (error) {
      status.textContent = error.message;
      return;
    }
    const sample = document.getElementById('funnel-sample');
    sample.textContent = `Input sample: ${data.sample.name} (`;
    for (const part of data.sample.formula.split(/(\d+)/)) {
      if (/^\d+$/.test(part)) {
        const count = document.createElement('sub');
        count.textContent = part;
        sample.append(count);
      } else sample.append(part);
    }
    sample.append(')');
    const provenance = document.getElementById('funnel-provenance');
    if (data.source) {
      provenance.textContent = data.illustrative ? 'Based on ' : '';
      const source = document.createElement('a');
      source.href = data.source.path;
      source.textContent = data.source.provider;
      provenance.append(source);
    } else provenance.textContent = 'Illustrative data';
    const variantCount = data.attempts.filter(attempt => attempt.variant_of !== undefined).length;
    if (variantCount) provenance.append(` · ${variantCount} SMILES variant${variantCount === 1 ? '' : 's'}`);
    if (!data.attempts.length) { status.textContent = 'No generation outputs.'; return; }

    const plot = document.getElementById('funnel-plot');
    const svg = document.getElementById('funnel-paths');
    const body = document.getElementById('funnel-attempts');
    const caption = document.getElementById('funnel-caption');
    const count = document.getElementById('funnel-count');
    const namespace = 'http://www.w3.org/2000/svg';
    const colors = ['#215b8b', '#5c7396', '#76649b', '#327d7b', '#8a743c'];
    const selections = new Map([
      ['all', { label: 'Generation outputs', attempts: data.attempts }],
      ['parsed', { label: 'Candidates', attempts: data.parsed }],
      ['formula', { label: 'Formula-matched candidates', attempts: data.formulaMatched }],
      ['hypotheses', { label: 'Distinct hypotheses', attempts: data.formulaMatched }],
      ['invalid', { label: 'Invalid outputs', attempts: data.invalid }],
      ['mismatch', { label: 'Formula mismatches', attempts: data.formulaMismatch }],
    ]);
    data.hypotheses.forEach((attempts, index) => selections.set(`hypothesis-${index}`, {
      label: `Hypothesis ${index + 1}`, attempts,
    }));
    data.attempts.forEach(attempt => selections.set(`output-${attempt.number}`, {
      label: `Output ${attempt.number}`, attempts: [attempt],
    }));
    const bands = data.hypotheses.map((attempts, index) => ({
      key: `hypothesis-${index}`, attempts, color: colors[index % colors.length],
    }));
    bands.push({ key: 'mismatch', attempts: data.formulaMismatch, color: '#ac783c' },
      { key: 'invalid', attempts: data.invalid, color: '#82909c' });
    const unit = 300 / data.attempts.length;
    const top = 100;
    const outputHeight = Math.max(36, unit + 8), outputPitch = outputHeight + 4;
    const outputBottom = top + data.attempts.length * outputPitch - 4;
    const cardHeights = data.hypotheses.map(group => Math.max(group[0].is_match ? 144 : 116, group.length * unit + 12));
    const cardSpace = cardHeights.reduce((sum, height) => sum + height + 12, 0);
    const rejectionCenter = Math.max(480, cardSpace + 24, outputBottom + 24);
    const rejectedSize = Math.max(data.invalid.length, data.formulaMismatch.length) * unit;
    const rejectionLabelY = rejectionCenter + rejectedSize / 2 + 16;
    const height = Math.max(rejectionLabelY + 80, cardSpace + 94);
    plot.style.height = `${height}px`;
    svg.setAttribute('viewBox', `0 0 1080 ${height}`);

    function svgElement(tag, attributes) {
      const element = document.createElementNS(namespace, tag);
      for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
      svg.append(element);
      return element;
    }

    function ribbon(x1, y1, x2, y2, band, attempt) {
      const thickness = unit, middle = (x1 + x2) / 2;
      svgElement('path', {
        d: `M${x1},${y1} C${middle},${y1} ${middle},${y2} ${x2},${y2} L${x2},${y2 + thickness} C${middle},${y2 + thickness} ${middle},${y1 + thickness} ${x1},${y1 + thickness} Z`,
        fill: band.color, class: 'funnel-ribbon', 'data-output': attempt.number,
      });
    }

    function button(key, label, value, x, y, width = 172) {
      const element = document.createElement('button');
      element.type = 'button';
      element.className = 'funnel-node funnel-stage';
      element.dataset.selection = key;
      element.setAttribute('aria-pressed', 'false');
      element.style.left = `${x}px`;
      element.style.top = `${y}px`;
      element.style.width = `${width}px`;
      const title = document.createElement('span');
      title.textContent = label;
      const total = document.createElement('strong');
      total.textContent = value;
      element.append(title, total);
      plot.append(element);
      return element;
    }

    button('all', 'Generation outputs', data.attempts.length, 0, 8, 240);
    const outputNodes = new Map();
    for (const attempt of data.attempts) {
      const output = button(`output-${attempt.number}`, '', '', 0, top + (attempt.number - 1) * outputPitch, 240);
      output.classList.remove('funnel-stage');
      output.classList.add('funnel-output');
      output.style.height = `${outputHeight}px`;
      output.setAttribute('aria-label', `Output ${attempt.number}: ${attempt.smiles || '(empty)'}${attempt.variant_of ? `, variant of output ${attempt.variant_of}` : ''}`);
      const number = document.createElement('span');
      number.textContent = attempt.number;
      const code = document.createElement('code');
      code.textContent = attempt.smiles || '(empty)';
      output.replaceChildren(number, code);
      outputNodes.set(attempt.number, output);
    }
    button('parsed', 'Candidates', data.parsed.length, 268, 8);
    button('formula', 'Formula-matched', data.formulaMatched.length, 548, 8);
    button('hypotheses', 'Distinct hypotheses', data.hypotheses.length, 852, 8, 216);
    button('invalid', 'Invalid outputs', data.invalid.length, 268, rejectionLabelY).style.height = '64px';
    button('mismatch', 'Formula mismatches', data.formulaMismatch.length, 548, rejectionLabelY).style.height = '64px';
    for (const [label, key] of [['RDKit parsing', 'parsed'], ['Formula filter', 'formula'], ['Group by identity', 'hypotheses']]) {
      const stage = plot.querySelector(`[data-selection="${key}"]`);
      const operation = document.createElement('span');
      operation.className = 'funnel-operation';
      operation.textContent = label;
      operation.style.left = `${Number.parseFloat(stage.style.left) + Number.parseFloat(stage.style.width) / 2}px`;
      plot.append(operation);
    }
    const drawings = [];
    let offset = 0, cardY = 94;
    for (const band of bands) {
      const amount = band.attempts.length, size = amount * unit, y = top + offset;
      for (const [index, attempt] of band.attempts.entries()) {
        const node = outputNodes.get(attempt.number);
        node.style.setProperty('--hypothesis-color', band.color);
        const sourceY = Number.parseFloat(node.style.top) + (outputHeight - unit) / 2;
        const parsedY = y + index * unit;
        if (band.key === 'invalid') {
          ribbon(240, sourceY, 344, rejectionCenter - size / 2 + index * unit, band, attempt);
        } else {
          ribbon(240, sourceY, 344, parsedY, band, attempt);
          if (band.key === 'mismatch') {
            ribbon(364, parsedY, 624, rejectionCenter - size / 2 + index * unit, band, attempt);
          } else {
            ribbon(364, parsedY, 624, parsedY, band, attempt);
            ribbon(644, parsedY, 852, cardY + (cardHeights[drawings.length] - size) / 2 + index * unit, band, attempt);
          }
        }
      }
      if (band.key !== 'invalid' && band.key !== 'mismatch') {
        const index = drawings.length, cardHeight = cardHeights[index];
        const card = button(band.key, `Hypothesis ${index + 1}`, `× ${amount}`, 852, cardY, 216);
        card.classList.remove('funnel-stage');
        card.classList.add('funnel-hypothesis');
        card.style.height = `${cardHeight}px`;
        card.style.setProperty('--hypothesis-color', band.color);
        const image = document.createElement('span');
        image.className = 'funnel-molecule';
        const fallback = document.createElement('code');
        fallback.textContent = band.attempts[0].canon_smiles;
        image.append(fallback);
        card.append(image);
        if (band.attempts[0].is_match) {
          const match = document.createElement('span');
          match.className = 'funnel-match';
          match.textContent = 'Reference match';
          card.append(match);
        }
        const frequency = amount / data.attempts.length;
        card.setAttribute('aria-label', `Hypothesis ${index + 1}: ${amount} of ${data.attempts.length} outputs (${new Intl.NumberFormat('en', { style: 'percent', maximumFractionDigits: 1 }).format(frequency)})${band.attempts[0].is_match ? ', reference match' : ''}`);
        drawings.push({ image, smiles: band.attempts[0].canon_smiles });
        cardY += cardHeight + 12;
      }
      offset += size;
    }
    for (const [x, y, amount] of [[344, top, data.parsed.length], [624, top, data.formulaMatched.length],
      [344, rejectionCenter - data.invalid.length * unit / 2, data.invalid.length],
      [624, rejectionCenter - data.formulaMismatch.length * unit / 2, data.formulaMismatch.length]]) {
      svgElement('rect', { x, y, width: 20, height: amount * unit, fill: '#202932' });
    }

    function select(key) {
      const selection = selections.get(key);
      const selected = new Set(selection.attempts.map(attempt => attempt.number));
      for (const element of plot.querySelectorAll('button')) element.setAttribute('aria-pressed', String(element.dataset.selection === key));
      for (const path of svg.querySelectorAll('path')) path.classList.toggle('dimmed', !selected.has(Number(path.dataset.output)));
      caption.textContent = selection.label;
      count.textContent = `${selection.attempts.length} / ${data.attempts.length} outputs`;
      body.replaceChildren(...selection.attempts.map(attempt => {
        const row = document.createElement('tr');
        const number = document.createElement('th');
        number.scope = 'row';
        number.textContent = attempt.number;
        const smiles = document.createElement('td');
        const code = document.createElement('code');
        code.textContent = attempt.smiles || '(empty)';
        smiles.append(code);
        const origin = document.createElement('td');
        origin.textContent = attempt.variant_of ? `Variant of output ${attempt.variant_of}` : data.source?.provider || 'Illustrative';
        const result = document.createElement('td');
        result.textContent = !attempt.is_valid ? 'Invalid' : !attempt.is_sum_ok ? 'Formula mismatch'
          : attempt.is_match ? 'Reference match' : 'Formula match';
        row.append(number, smiles, origin, result);
        return row;
      }));
      document.getElementById('funnel-table-scroll').scrollTop = 0;
    }
    plot.addEventListener('click', event => {
      const target = event.target.closest('button[data-selection]');
      if (target) select(target.dataset.selection);
    });
    plot.addEventListener('focusin', event => {
      // Firefox can leave a partially visible focused card clipped.
      const target = event.target.closest('button[data-selection]');
      if (!target) return;
      const scrollArea = plot.parentElement;
      const bounds = scrollArea.getBoundingClientRect();
      const left = bounds.left + scrollArea.clientLeft;
      const right = left + scrollArea.clientWidth;
      const rect = target.getBoundingClientRect();
      if (rect.left < left + 4) scrollArea.scrollLeft += rect.left - left - 4;
      else if (rect.right > right - 4) scrollArea.scrollLeft += rect.right - right + 4;
    });
    section.addEventListener('keydown', event => {
      if (event.key === 'Escape') { event.preventDefault(); select('all'); }
    });
    select('all');
    document.getElementById('funnel-content').hidden = false;

    async function drawMolecules() {
      observer.disconnect();
      retry.hidden = true;
      status.textContent = 'Loading molecular drawings…';
      let rdkit;
      try { rdkit = await loadRDKit(); }
      catch {
        status.textContent = 'Cannot load molecular drawings: RDKit could not be loaded from jsDelivr.';
        retry.hidden = false;
        return;
      }
      for (const [index, drawing] of drawings.entries()) {
        let molecule;
        try {
          molecule = rdkit.get_mol(drawing.smiles);
          if (!molecule) {
            status.textContent = `Cannot draw hypothesis ${index + 1}: RDKit could not parse its canonical SMILES.`;
            return;
          }
          drawing.image.innerHTML = molecule.get_svg(200, 76);
          drawing.image.setAttribute('aria-hidden', 'true');
        } catch {
          status.textContent = `Cannot draw hypothesis ${index + 1} from its canonical SMILES.`;
          retry.hidden = false;
          return;
        } finally { molecule?.delete(); }
      }
      status.textContent = '';
    }
    retry.addEventListener('click', drawMolecules);
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) drawMolecules();
    }, { rootMargin: '300px' });
    if (drawings.length) observer.observe(section);
  }
  if (typeof document !== 'undefined') mount();
})();
