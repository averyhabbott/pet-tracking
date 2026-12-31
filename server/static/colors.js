// Color dropdowns: show the picked color, and close after a tap, Enter, Escape or a tap elsewhere.
for (const menu of document.querySelectorAll('.colors')) {
  const button = menu.querySelector('summary');
  menu.addEventListener('change', e => {
    button.querySelector('i').className = e.target.value;
    button.querySelector('span').textContent = e.target.nextElementSibling.nextElementSibling.textContent;
  });
  // Arrow keys click the hidden input itself, so those keep the menu open.
  menu.querySelector('div').addEventListener('click', e => { if (e.target.tagName !== 'INPUT') setTimeout(() => { menu.open = false; }); });
  menu.addEventListener('keydown', e => {
    if (menu.open && (e.key === 'Escape' || e.key === 'Enter' && e.target !== button)) { e.preventDefault(); menu.open = false; button.focus(); }
  });
  document.addEventListener('click', e => { if (!menu.contains(e.target)) menu.open = false; });
}
