// The due panels in the top bar, and the timed refresh, which waits while a panel is open.
const bar = document.querySelector('.top');
document.querySelectorAll('.due-panel').forEach(p => p.addEventListener('beforetoggle', e => {
  if (e.newState === 'open') p.style.setProperty('--top', bar.getBoundingClientRect().bottom + 'px');
}));
const seconds = +document.body.dataset.reload;
if (seconds) setInterval(() => { if (!document.querySelector('.due-panel:popover-open')) location.reload(); }, seconds * 1000);
