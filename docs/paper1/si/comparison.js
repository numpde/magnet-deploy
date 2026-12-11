(() => {
  const table = document.getElementById('evaluation-figures');
  const modeControls = document.getElementById('comparison-mode');
  const modes = [...modeControls.querySelectorAll('input')];
  const viewer = document.getElementById('comparison-viewer');
  const title = document.getElementById('comparison-title');
  const budget = document.getElementById('comparison-budget');
  const toggle = document.getElementById('comparison-toggle');
  const stateLabels = [document.getElementById('comparison-first'), document.getElementById('comparison-second')];
  const imageArea = document.getElementById('comparison-images');
  const status = document.getElementById('comparison-status');
  const sources = [...table.tHead.rows[0].cells].slice(2).map(cell => cell.textContent);
  const figures = [...table.tBodies[0].rows].flatMap(row =>
    [...row.cells].slice(2).map((cell, index) => ({
      analysis: row.cells[0].textContent,
      budget: Number(row.cells[1].textContent),
      source: sources[index],
      pdf: cell.querySelector('a').getAttribute('href'),
      cell,
    }))
  );
  let shown = figures.find(figure => figure.budget === 64 && figure.source === 'NMRexp');
  let pair = [];
  let previews = [];
  let loadRevision = 0;

  function comparisonMode() {
    return modes.find(input => input.checked).value;
  }

  function partnerFor(figure, mode) {
    return figures.find(other => other.analysis === figure.analysis && (
      mode === 'dataset'
        ? other.budget === figure.budget && other.source !== figure.source
        : other.source === figure.source && other.budget !== figure.budget
    ));
  }

  function updateSelection() {
    for (const figure of figures) {
      figure.input.checked = figure === shown;
      figure.input.disabled = !partnerFor(figure, comparisonMode());
      figure.cell.classList.toggle('comparison-pair', pair.includes(figure));
      figure.cell.classList.toggle('comparison-current', figure === shown);
    }
    const budgetMode = modes.find(input => input.value === 'budget');
    budgetMode.disabled = !partnerFor(shown, 'budget');
    title.textContent = `${shown.analysis}${comparisonMode() === 'budget' ? ` · ${shown.source}` : ''}`;
    budget.textContent = `K = ${shown.budget} generation attempts`;
    pair.forEach((figure, index) => {
      stateLabels[index].textContent = comparisonMode() === 'dataset' ? figure.source : `K = ${figure.budget}`;
      if (previews[index]) previews[index].style.visibility = figure === shown ? 'visible' : 'hidden';
    });
    const selectedIndex = pair.indexOf(shown);
    toggle.setAttribute('aria-pressed', String(selectedIndex === 1));
    toggle.setAttribute('aria-label', stateLabels[1].textContent);
  }

  function chooseFigure(figure) {
    shown = figure;
    const partner = partnerFor(shown, comparisonMode());
    const nextPair = figures.filter(candidate => candidate === shown || candidate === partner);
    const changedPair = nextPair.some((candidate, index) => candidate !== pair[index]);
    pair = nextPair;
    updateSelection();
    if (!changedPair) return;

    const revision = ++loadRevision;
    const requestedPair = pair;
    previews = [];
    imageArea.replaceChildren();
    viewer.setAttribute('aria-busy', 'true');
    toggle.disabled = true;
    status.textContent = 'Loading figures…';
    figures.forEach(figure => { figure.cell.querySelector('a').hidden = true; });
    const pendingPreviews = requestedPair.map(candidate => {
      const image = new Image();
      image.alt = `${candidate.analysis}, ${candidate.source}, K = ${candidate.budget}`;
      image.src = candidate.pdf.replace(/\.pdf$/, '.svg');
      return image;
    });
    Promise.all(pendingPreviews.map(image => image.decode())).then(() => {
      // A quick second selection must never be replaced by an older load.
      if (revision !== loadRevision) return;
      previews = pendingPreviews;
      imageArea.replaceChildren(...previews);
      viewer.setAttribute('aria-busy', 'false');
      toggle.disabled = false;
      status.textContent = '';
      updateSelection();
    }, () => {
      if (revision !== loadRevision) return;
      viewer.setAttribute('aria-busy', 'false');
      figures.forEach(figure => { figure.cell.querySelector('a').hidden = false; });
      status.textContent = 'Cannot display the comparison: a figure preview could not be loaded. Use the PDF links in the table.';
    });
  }

  figures.forEach((figure, index) => {
    const label = document.createElement('label');
    label.className = 'figure-choice';
    const input = document.createElement('input');
    input.type = 'radio';
    input.name = 'comparison-figure';
    input.value = String(index);
    input.setAttribute('aria-label', `Compare ${figure.source}, K = ${figure.budget}: ${figure.analysis}`);
    input.addEventListener('change', () => chooseFigure(figure));
    figure.input = input;
    label.append(input);
    figure.cell.prepend(label);
    figure.cell.addEventListener('click', event => {
      if (!event.target.closest('label, a')) {
        input.focus();
        input.click();
      }
    });
  });
  modes.forEach(input => input.addEventListener('change', () => chooseFigure(shown)));
  toggle.addEventListener('click', () => chooseFigure(pair.find(figure => figure !== shown)));
  const observer = new IntersectionObserver(entries => {
    if (entries.some(entry => entry.isIntersecting)) startComparison();
  }, { rootMargin: '400px' });

  function startComparison() {
    observer.disconnect();
    chooseFigure(shown);
    modeControls.hidden = false;
    viewer.hidden = false;
  }

  if (location.hash === '#evaluation') startComparison();
  else observer.observe(table);
})();
