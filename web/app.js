(() => {
  const nav = document.querySelector('.nav');
  const navToggle = document.querySelector('.nav__toggle');
  const navLinks = document.querySelectorAll('.nav__links a');
  const progress = document.querySelector('.scroll-progress span');

  /* 移动端导航 */
  if (navToggle && nav) {
    navToggle.addEventListener('click', () => {
      const open = nav.classList.toggle('is-open');
      navToggle.setAttribute('aria-expanded', String(open));
      navToggle.setAttribute('aria-label', open ? '关闭导航' : '打开导航');
    });
    navLinks.forEach((link) => {
      link.addEventListener('click', () => {
        nav.classList.remove('is-open');
        navToggle.setAttribute('aria-expanded', 'false');
        navToggle.setAttribute('aria-label', '打开导航');
      });
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && nav.classList.contains('is-open')) {
        nav.classList.remove('is-open');
        navToggle.setAttribute('aria-expanded', 'false');
        navToggle.focus();
      }
    });
  }

  /* 滚动进度与导航描边 */
  let ticking = false;
  const onScroll = () => {
    if (ticking) return;
    ticking = true;
    requestAnimationFrame(() => {
      const max = document.documentElement.scrollHeight - window.innerHeight;
      const ratio = max > 0 ? Math.min(window.scrollY / max, 1) : 0;
      if (progress) progress.style.width = (ratio * 100).toFixed(2) + '%';
      if (nav) nav.classList.toggle('is-scrolled', window.scrollY > 8);
      ticking = false;
    });
  };
  window.addEventListener('scroll', onScroll, { passive: true });
  onScroll();

  /* 当前章节高亮 */
  const sections = [...document.querySelectorAll('main section[id]')];
  const linkFor = (id) => document.querySelector(`.nav__links a[href="#${id}"]`);
  if ('IntersectionObserver' in window && sections.length) {
    const visible = new Map();
    const navObserver = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        visible.set(entry.target.id, entry.isIntersecting ? entry.intersectionRatio : 0);
      });
      let best = null;
      let bestRatio = 0;
      visible.forEach((ratio, id) => {
        if (ratio > bestRatio) { best = id; bestRatio = ratio; }
      });
      navLinks.forEach((link) => link.classList.remove('is-active'));
      if (best) {
        const link = linkFor(best);
        if (link) link.classList.add('is-active');
      }
    }, { rootMargin: '-30% 0px -55% 0px', threshold: [0, .15, .4, .75] });
    sections.forEach((section) => navObserver.observe(section));
  }

  /* 流程分步 */
  const tabs = [...document.querySelectorAll('.flow__step')];
  const panels = [...document.querySelectorAll('.flow__panel')];

  const showStep = (index) => {
    tabs.forEach((tab, i) => {
      const active = i === index;
      tab.classList.toggle('is-active', active);
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
    });
    panels.forEach((panel, i) => {
      panel.hidden = i !== index;
      panel.classList.toggle('is-active', i === index);
    });
  };

  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => showStep(index));
    tab.addEventListener('keydown', (e) => {
      const keys = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 };
      if (e.key in keys) {
        e.preventDefault();
        const next = (index + keys[e.key] + tabs.length) % tabs.length;
        showStep(next);
        tabs[next].focus();
      } else if (e.key === 'Home') {
        e.preventDefault(); showStep(0); tabs[0].focus();
      } else if (e.key === 'End') {
        e.preventDefault(); showStep(tabs.length - 1); tabs[tabs.length - 1].focus();
      }
    });
  });

  /* 大图查看 */
  const dialog = document.getElementById('lightbox');
  const dialogImg = dialog ? dialog.querySelector('img') : null;
  const dialogCaption = dialog ? dialog.querySelector('.lightbox__caption') : null;
  const closeBtn = dialog ? dialog.querySelector('.lightbox__close') : null;

  if (dialog && dialogImg && typeof dialog.showModal === 'function') {
    document.querySelectorAll('[data-lightbox]').forEach((trigger) => {
      trigger.addEventListener('click', () => {
        const source = trigger.getAttribute('data-lightbox');
        const inner = trigger.querySelector('img');
        dialogImg.src = source;
        dialogImg.alt = inner ? inner.alt : '界面大图';
        if (dialogCaption) dialogCaption.textContent = trigger.getAttribute('data-caption') || '';
        dialog.showModal();
        document.body.style.overflow = 'hidden';
      });
    });
    const close = () => {
      dialog.close();
      document.body.style.overflow = '';
      dialogImg.removeAttribute('src');
    };
    if (closeBtn) closeBtn.addEventListener('click', close);
    dialog.addEventListener('click', (e) => {
      if (e.target === dialog) close();
    });
    dialog.addEventListener('close', () => {
      document.body.style.overflow = '';
      dialogImg.removeAttribute('src');
    });
  }

})();
