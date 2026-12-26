// On a phone the menu covers the page, so close it once a section is chosen.
document.querySelectorAll('.unstacked-menu a').forEach((link) => link.addEventListener('click', () => {
  const panel = document.getElementById('navbar-collapse');
  if (panel.classList.contains('show')) bootstrap.Collapse.getOrCreateInstance(panel).hide();
}));
