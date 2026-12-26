// Switching cards: one row that scrolls, with arrows. `data-continuous` also
// moves it by itself, round and round, until the reader takes over.
const scrollRow = (row) => {
  const cards = [...row.children];
  const controls = document.createElement('div');
  controls.className = 'card-scroll-controls';
  const [previous, next] = [['\u2039', 'Previous cards'], ['\u203a', 'Next cards']].map(([text, label]) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'card-scroll-arrow';
    button.textContent = text;
    button.setAttribute('aria-label', label);
    controls.append(button);
    return button;
  });
  row.before(controls);

  // Readers who ask for less motion get the arrows only.
  const loop = 'continuous' in row.dataset
    && !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  let moving = loop;
  let period = 0; // width of one round of cards; 0 when the row does not go round
  let position = 0;
  let last = null;
  let width = 0;

  const ends = () => {
    previous.disabled = !period && row.scrollLeft <= 1;
    next.disabled = !period && row.scrollLeft + row.clientWidth >= row.scrollWidth - 1;
  };
  const update = () => {
    row.querySelectorAll('[data-clone]').forEach((copy) => copy.remove());
    row.classList.remove('is-looping');
    period = 0;
    position = 0;
    row.scrollLeft = 0;
    width = row.clientWidth;
    const overflows = row.scrollWidth > width + 1;
    controls.hidden = !overflows;
    const shown = cards.filter((card) => !card.hidden);
    if (overflows && loop) {
      // A second set of cards behind the first hides the jump back to the start.
      const copies = shown.map((card) => {
        const copy = card.cloneNode(true);
        copy.setAttribute('data-clone', '');
        copy.setAttribute('aria-hidden', 'true');
        copy.inert = true;
        copy.querySelectorAll('[id]').forEach((item) => item.removeAttribute('id'));
        return copy;
      });
      row.append(...copies);
      row.classList.add('is-looping');
      period = copies[0].offsetLeft - shown[0].offsetLeft;
    }
    ends();
  };

  const move = (direction) => {
    moving = false;
    const shown = cards.filter((card) => !card.hidden);
    const step = shown.length > 1
      ? shown[1].offsetLeft - shown[0].offsetLeft : row.clientWidth;
    if (period) {
      // Jump a whole round first (it looks the same), so there is room to move.
      if (direction > 0 && row.scrollLeft >= period) row.scrollLeft -= period;
      if (direction < 0 && row.scrollLeft < step) {
        const ahead = row.scrollLeft + period;
        row.scrollLeft = ahead <= row.scrollWidth - row.clientWidth ? ahead : row.scrollLeft;
      }
    }
    row.scrollBy({ left: direction * step, behavior: 'smooth' });
  };
  previous.addEventListener('click', () => move(-1));
  next.addEventListener('click', () => move(1));
  // Swiping or scrolling the row by hand is taking over too.
  row.addEventListener('touchstart', () => { moving = false; }, { passive: true });
  row.addEventListener('wheel', (event) => {
    if (Math.abs(event.deltaX) > Math.abs(event.deltaY)) moving = false;
  }, { passive: true });
  row.addEventListener('scroll', ends, { passive: true });
  window.addEventListener('resize', () => { if (row.clientWidth !== width) update(); });

  // 30 pixels a second; it waits while a reader is pointing at or in the row.
  const tick = (now) => {
    if (!moving) return;
    const elapsed = last === null ? 0 : Math.min(now - last, 100);
    last = now;
    if (period && !row.matches(':hover') && !row.contains(document.activeElement)) {
      position = (position + elapsed * 0.03) % period;
      row.scrollLeft = position;
    } else {
      position = row.scrollLeft;
    }
    window.requestAnimationFrame(tick);
  };

  update();
  if (moving) window.requestAnimationFrame(tick);
  return update;
};

document.querySelectorAll('.data-cards-widget').forEach((widget) => {
  const buttons = widget.querySelectorAll('.data-card-filter');
  const cards = widget.querySelectorAll('[data-card-filters]');
  const empty = widget.querySelector('[data-card-empty]');
  const row = widget.querySelector('[data-scroll-row]');
  // The public site ships the buttons hidden, so they only appear with script.
  widget.querySelector('.data-card-filters')?.removeAttribute('hidden');
  const updateRow = row && scrollRow(row);
  buttons.forEach((button) => button.addEventListener('click', () => {
    const selected = button.dataset.cardFilter;
    let visible = 0;
    buttons.forEach((item) => {
      const active = item === button;
      item.classList.toggle('is-active', active);
      item.setAttribute('aria-pressed', String(active));
    });
    cards.forEach((card) => {
      const show = selected === 'all' || card.dataset.cardFilters.split(' ').includes(selected);
      card.hidden = !show;
      if (show) visible += 1;
    });
    if (empty) empty.hidden = visible !== 0;
    if (updateRow) updateRow();
  }));
});
