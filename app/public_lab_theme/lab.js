// The lab theme: light/dark/auto switch and the search dialog. Without scripts
// the page is light and both controls stay hidden.
(function () {
  window.base_url = document.currentScript.dataset.base; // read by MkDocs search
  const root = document.documentElement;
  const dark = window.matchMedia('(prefers-color-scheme: dark)');
  let choice = 'auto';
  try { choice = localStorage.getItem('theme') || 'auto'; } catch (error) { /* private mode */ }
  if (!['auto', 'light', 'dark'].includes(choice)) choice = 'auto';
  const apply = () => root.setAttribute('data-bs-theme',
    choice === 'dark' || (choice === 'auto' && dark.matches) ? 'dark' : 'light');
  apply();
  dark.addEventListener('change', apply);

  document.addEventListener('DOMContentLoaded', () => {
    const box = document.querySelector('.theme');
    const select = box.querySelector('select');
    select.value = choice;
    select.addEventListener('change', () => {
      choice = select.value;
      apply();
      try { localStorage.setItem('theme', choice); } catch (error) { /* not remembered */ }
    });
    box.hidden = false;

    const dialog = document.querySelector('dialog.search');
    const open = document.querySelector('.search-open');
    open.addEventListener('click', () => {
      dialog.showModal();
      dialog.querySelector('input').focus();
    });
    // A result on the current page only scrolls, so close the dialog ourselves.
    dialog.addEventListener('click', (event) => {
      if (event.target.closest('a') || event.target === dialog) dialog.close();
    });
    open.hidden = false;
  });
})();
