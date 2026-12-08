(() => {
  const runs = document.querySelector('.training-runs');
  let drag = null;
  let suppressClick = false;

  runs.addEventListener('pointerdown', event => {
    suppressClick = false;
    if (event.pointerType !== 'mouse' || event.button !== 0 || event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target.closest('a, button, input, select, textarea')) return;
    // The native scrollbar keeps its own pointer handling.
    if (event.clientY >= runs.getBoundingClientRect().top + runs.clientTop + runs.clientHeight) return;
    drag = { pointerId: event.pointerId, startX: event.clientX, startScroll: runs.scrollLeft, moved: false };
  });

  window.addEventListener('pointermove', event => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    const distance = event.clientX - drag.startX;
    if (!drag.moved && Math.abs(distance) < 6) return;
    if (!drag.moved) {
      drag.moved = true;
      runs.setPointerCapture(event.pointerId);
      runs.classList.add('dragging');
      window.getSelection()?.removeAllRanges();
    }
    event.preventDefault();
    runs.scrollLeft = drag.startScroll - distance;
  });

  function endDrag(event) {
    if (!drag || (event.type !== 'blur' && event.pointerId !== drag.pointerId)) return;
    const endedDrag = drag;
    drag = null;
    suppressClick = event.type === 'pointerup' && endedDrag.moved;
    runs.classList.remove('dragging');
    if (runs.hasPointerCapture(endedDrag.pointerId)) runs.releasePointerCapture(endedDrag.pointerId);
  }

  window.addEventListener('pointerup', endDrag);
  window.addEventListener('pointercancel', endDrag);
  window.addEventListener('blur', endDrag);
  runs.addEventListener('lostpointercapture', endDrag);
  runs.addEventListener('click', event => {
    if (!suppressClick) return;
    suppressClick = false;
    event.preventDefault();
    event.stopPropagation();
  }, true);
  runs.classList.add('draggable');
})();
