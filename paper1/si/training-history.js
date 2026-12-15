(() => {
  const runs = document.querySelector('.training-runs');
  let drag = null;

  runs.addEventListener('pointerdown', event => {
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
    const { pointerId } = drag;
    drag = null;
    runs.classList.remove('dragging');
    if (runs.hasPointerCapture(pointerId)) runs.releasePointerCapture(pointerId);
  }

  window.addEventListener('pointerup', endDrag);
  window.addEventListener('pointercancel', endDrag);
  window.addEventListener('blur', endDrag);
  runs.addEventListener('lostpointercapture', endDrag);
  runs.classList.add('draggable');
})();
