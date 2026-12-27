// Show only the chosen animal's ranges. Options are taken out, because Safari can't hide them.
for (const form of document.querySelectorAll('form')) {
  const animal = form.elements.animal_id, range = form.elements.range_id;
  if (!animal || !range) continue;
  const groups = [...range.querySelectorAll('optgroup')], manage = form.querySelector('.manage'), link = manage.querySelector('a');
  const narrow = () => {
    const picked = range.value;
    groups.forEach(g => g.remove());
    const own = groups.find(g => g.dataset.animal === animal.value);
    if (own) range.append(own);
    range.value = own && [...own.children].some(o => o.value === picked) ? picked : '';
    range.disabled = !own;
    manage.hidden = !animal.value;
    link.href = link.dataset.to.replace('/0/', `/${animal.value}/`);
  };
  animal.addEventListener('change', narrow);
  narrow();
}
