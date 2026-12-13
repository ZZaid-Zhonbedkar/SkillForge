(function () {
  const root = document.documentElement;
  const toggle = document.querySelector('[data-theme-toggle]');
  const storedTheme = localStorage.getItem('skillforge-theme');
  if (storedTheme === 'dark') root.dataset.theme = 'dark';

  function updateThemeIcon() {
    if (!toggle) return;
    toggle.setAttribute('aria-label', root.dataset.theme === 'dark' ? 'Use light theme' : 'Use dark theme');
    toggle.innerHTML = root.dataset.theme === 'dark'
      ? '<i data-lucide="sun" style="width:17px"></i>'
      : '<i data-lucide="moon" style="width:17px"></i>';
    if (window.lucide) window.lucide.createIcons();
  }
  toggle?.addEventListener('click', () => {
    root.dataset.theme = root.dataset.theme === 'dark' ? '' : 'dark';
    localStorage.setItem('skillforge-theme', root.dataset.theme || 'light');
    updateThemeIcon();
  });
  window.addEventListener('scroll', () => document.querySelector('.navbar')?.classList.toggle('is-scrolled', window.scrollY > 8), { passive: true });
  if (window.lucide) window.lucide.createIcons();
  updateThemeIcon();
}());
