(() => {
  const panel = document.getElementById('serialization-replay');
  const moleculeSelect = document.getElementById('replay-molecule');
  const pathSelect = document.getElementById('replay-path');
  const previous = document.getElementById('replay-previous');
  const next = document.getElementById('replay-next');
  const play = document.getElementById('replay-play');
  const restart = document.getElementById('replay-restart');
  const progress = document.getElementById('replay-progress');
  const status = document.getElementById('replay-status');
  const before = document.getElementById('replay-before');
  const choices = document.getElementById('replay-choices');
  const selected = document.getElementById('replay-selected');
  const prefix = document.getElementById('replay-prefix');
  const lines = panel.querySelectorAll('[data-operation]');
  const { examples, grimace_version, rdkit_version } = serializationExamples;
  let position = 0;
  let timer = null;

  function currentPath() {
    return examples[moleculeSelect.selectedIndex].paths[pathSelect.selectedIndex];
  }

  function pause() {
    clearInterval(timer);
    timer = null;
    play.textContent = 'Play';
  }

  function render() {
    const path = currentPath();
    const complete = position === path.steps.length * 3;
    const operation = position % 3;
    const step = path.steps[Math.floor(position / 3)];
    previous.disabled = position === 0;
    next.disabled = complete;
    play.disabled = complete;
    lines.forEach(line => line.classList.toggle('active', !complete && Number(line.dataset.operation) === operation));
    choices.replaceChildren();
    if (complete) {
      before.textContent = '(no next token)';
      selected.textContent = '—';
      prefix.textContent = path.smiles;
      choices.textContent = 'None: the decoder is terminal.';
      progress.textContent = `${path.steps.length} tokens · complete`;
      status.textContent = `Completed ${examples[moleculeSelect.selectedIndex].name} serialization: ${path.smiles}.`;
      return;
    }
    before.textContent = step.prefix || '(empty)';
    selected.textContent = operation >= 1 ? step.selected : 'Not selected';
    prefix.textContent = operation === 2 ? step.after : '—';
    for (const token of step.choices) {
      const chip = document.createElement('code');
      chip.className = 'token';
      chip.textContent = token;
      chip.classList.toggle('selected', operation >= 1 && token === step.selected);
      choices.append(chip);
    }
    progress.textContent = `Token ${Math.floor(position / 3) + 1} of ${path.steps.length} · ${['Read choices', 'Select token', 'Advance'][operation]}`;
    if (timer === null) {
      status.textContent = `${progress.textContent}. Prefix before: ${before.textContent}. Selected token: ${selected.textContent}. Prefix after: ${prefix.textContent}.`;
    }
  }

  function advance() {
    position += 1;
    if (position === currentPath().steps.length * 3) pause();
    render();
  }

  function reset() {
    pause();
    position = 0;
    status.textContent = 'Paused.';
    document.getElementById('replay-versions').textContent = `Seed ${currentPath().seed}; grimace-py ${grimace_version}; RDKit ${rdkit_version}. Random roots, noncanonical SMILES, stereochemistry disabled.`;
    render();
  }

  function selectMolecule() {
    pathSelect.replaceChildren(...examples[moleculeSelect.selectedIndex].paths.map((path, index) => new Option(String(index + 1), String(path.seed))));
    reset();
  }

  moleculeSelect.replaceChildren(...examples.map(example => new Option(example.name, example.name)));
  moleculeSelect.addEventListener('change', selectMolecule);
  pathSelect.addEventListener('change', reset);
  restart.addEventListener('click', reset);
  previous.addEventListener('click', () => {
    pause();
    position -= 1;
    status.textContent = 'Playback paused.';
    render();
  });
  next.addEventListener('click', () => {
    pause();
    status.textContent = 'Playback paused.';
    advance();
  });
  play.addEventListener('click', () => {
    if (timer !== null) {
      pause();
      status.textContent = 'Playback paused.';
    } else {
      play.textContent = 'Pause';
      status.textContent = 'Playing the saved decoder steps.';
      timer = setInterval(advance, 900);
    }
  });
  // Pause hidden pages so returning never skips past the reader's place.
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && timer !== null) {
      pause();
      status.textContent = 'Playback paused while this page was hidden.';
    }
  });
  selectMolecule();
  panel.hidden = false;
  document.getElementById('ethanol-fallback').hidden = true;
})();
