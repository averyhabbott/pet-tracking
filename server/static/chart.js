// Point at a graph, or drag a finger along it, to read the nearest value.
for (const plot of document.querySelectorAll('.plot[data-points]')) {
  const points = JSON.parse(plot.dataset.points), mark = plot.querySelector('.reading');
  const [value, when] = mark.querySelectorAll('b, span');
  const show = e => {
    const box = plot.getBoundingClientRect(), at = 100 * (e.clientX - box.left) / box.width;
    const p = points.reduce((a, b) => Math.abs(b[0] - at) < Math.abs(a[0] - at) ? b : a);
    mark.hidden = false;
    mark.style.left = `${p[0]}%`;
    mark.style.setProperty('--up', `${p[1]}%`);
    mark.classList.toggle('flip', p[0] > 50);
    value.textContent = p[2];
    when.textContent = p[3];
  };
  plot.addEventListener('pointermove', show);
  plot.addEventListener('pointerdown', show);
  plot.addEventListener('pointerleave', () => { mark.hidden = true; });
}

// Keep a graph that runs up to now current, unless its dates are being changed or the numbers are open.
const range = document.querySelector('form[data-refresh]');
if (range) {
  let changing = false;
  range.addEventListener('input', () => { changing = true; });
  setInterval(() => {
    if (!changing && !document.hidden && !range.contains(document.activeElement) && !document.querySelector('details[open]')) location.reload();
  }, 60000);
}
