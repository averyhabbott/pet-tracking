// "Select all" on the pages that log several animals at once.
const all = document.getElementById('all'), boxes = [...document.querySelectorAll('[name=animal]')];
all.addEventListener('change', () => boxes.forEach(b => b.checked = all.checked));
boxes.forEach(b => b.addEventListener('change', () => all.checked = boxes.every(x => x.checked)));
