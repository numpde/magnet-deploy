(() => {
  const table = document.getElementById('evaluation-figures');
  const modeControls = document.getElementById('comparison-mode');
  const modes = [...modeControls.querySelectorAll('input')];
  const viewer = document.getElementById('comparison-viewer');
  const title = document.getElementById('comparison-title');
  const stateControls = [...document.querySelectorAll('#comparison-state input')];
  const imageArea = document.getElementById('comparison-images');
  const caption = document.getElementById('comparison-caption');
  const pdfLink = document.getElementById('comparison-pdf');
  const status = document.getElementById('comparison-status');
  const limit = document.getElementById('comparison-limit');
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
    if (budgetMode.disabled) budgetMode.setAttribute('aria-describedby', 'comparison-limit');
    else budgetMode.removeAttribute('aria-describedby');
    limit.hidden = comparisonMode() !== 'budget' && !!partnerFor(shown, 'budget');
    title.textContent = `${shown.analysis} · ${comparisonMode() === 'dataset' ? `K = ${shown.budget}` : shown.source}`;
    caption.textContent = `${shown.source} · K = ${shown.budget}`;
    pdfLink.href = shown.pdf;
    pdfLink.setAttribute('aria-label', `Open ${shown.source}, K = ${shown.budget}: ${shown.analysis} (PDF)`);
    pair.forEach((figure, index) => {
      stateControls[index].checked = figure === shown;
      stateControls[index].nextElementSibling.textContent = comparisonMode() === 'dataset' ? figure.source : `K = ${figure.budget}`;
      if (previews[index]) previews[index].style.visibility = figure === shown ? 'visible' : 'hidden';
    });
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
    stateControls.forEach(input => { input.disabled = true; });
    status.textContent = 'Loading figures…';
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
      stateControls.forEach(input => { input.disabled = false; });
      status.textContent = '';
      updateSelection();
    }, () => {
      if (revision !== loadRevision) return;
      viewer.setAttribute('aria-busy', 'false');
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
    if (!partnerFor(figure, 'budget')) input.setAttribute('aria-describedby', 'comparison-limit');
    input.addEventListener('change', () => chooseFigure(figure));
    figure.input = input;
    label.append(input, 'View');
    figure.cell.prepend(label);
  });
  modes.forEach(input => input.addEventListener('change', () => chooseFigure(shown)));
  stateControls.forEach((input, index) => input.addEventListener('change', () => chooseFigure(pair[index])));
  chooseFigure(shown);
  modeControls.hidden = false;
  document.getElementById('comparison-instructions').hidden = false;
  viewer.hidden = false;
})();
