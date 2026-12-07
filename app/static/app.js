/* Берусь — клиент без сборки: чистый JS + Alpine.js (вендорен локально).
   Синхронизация: поллинг /api/sync раз в 30 сек + рефетч при возврате.
   Оверлеи и «назад» — через Nav (History API), тема — через data-theme. */
'use strict';

const MONTHS_SHORT = ['янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
const MONTHS_FULL = ['Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь', 'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь'];
const WEEKDAYS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
// лимиты блоков стартового экрана «Главная» (счётчики показывают полное число)
const HOME_LIMITS = { tasks: 3, events: 3, lists: 3 };
// версия сборки: бэкенд подставляет BUILD_STRING при отдаче файла
// (env BUILD либо mtime шелла); то же значение уходит в /api/config
const BUILD = 'BUILD_STRING';

function pad(n) { return String(n).padStart(2, '0'); }
function localDateStr(d) { return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; }
// русская плюрализация: 1 день / 2 дня / 5 дней
function pluralRu(n, one, few, many) {
  const m10 = n % 10, m100 = n % 100;
  if (m10 === 1 && m100 !== 11) return one;
  if (m10 >= 2 && m10 <= 4 && (m100 < 12 || m100 > 14)) return few;
  return many;
}
function urlBase64ToUint8Array(base64String) {
  const padding = '='.repeat((4 - base64String.length % 4) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = atob(base64);
  return Uint8Array.from([...raw].map(c => c.charCodeAt(0)));
}

function app() {
  return {
    // ------------------------------------------------------------- состояние
    me: null,
    users: [], lists: [], notes: [], items: [], shopping: [],
    tz: '',
    tab: 'home',
    personFilter: 'all',
    calCursor: new Date(),
    selectedDay: null,
    shopListId: null,
    shopNewTitle: '',
    sheet: null, quick: null, noteSheet: null, listSheet: null,
    settingsOpen: false,
    historyOpen: false,
    themeMode: 'system',
    loginForm: { login: '', password: '', error: '', busy: false },
    pwForm: { old: '', new: '' },
    userForm: { name: '', login: '', password: '' },
    resetUserId: null, resetPassword: '',
    push: { permission: 'default', subs: [], bannerDismissed: false },
    online: true,
    now: new Date(),
    toast: null,          // СТРОКА: совместимо со старым шеллом (x-text="toast")
    toastAction: null,    // { label, run } — кнопка отдельно от текста
    weekdayNames: WEEKDAYS,
    pendingItem: null,
    pendingTab: null,
    _toastTimer: null,
    _bursts: 0,
    _filterRestored: false,
    _mq: null,
    _swipeY: null,
    _swipeEl: null,

    // ------------------------------------------------------------------ init
    async init() {
      this.calCursor = new Date();
      this.calCursor.setDate(1);
      this.selectedDay = localDateStr(new Date());  // календарь открывается с сегодняшним днём
      this.push.permission = ('Notification' in window) ? Notification.permission : 'unsupported';

      // deep-link читаем ДО initRoot: корневой replaceState очищает query
      const params = new URLSearchParams(location.search);
      if (params.get('item')) this.pendingItem = Number(params.get('item'));
      const tabParam = params.get('tab');  // пуш планирования ведёт на «Дела»
      if (['home', 'tasks', 'calendar', 'shopping'].includes(tabParam)) this.pendingTab = tabParam;
      // корневая запись истории = вкладка «Главная»; deep-link ляжет поверх неё
      Nav.initRoot();

      // оверлеи: единый источник правды — popstate (Nav)
      Nav.register('item', {
        show: p => { this.sheet = this.buildSheet(p); },
        hide: () => { this.sheet = null; },
      });
      Nav.register('quick', { show: p => { this.quick = p; }, hide: () => { this.quick = null; } });
      Nav.register('note', { show: p => { this.noteSheet = p; }, hide: () => { this.noteSheet = null; } });
      Nav.register('list', { show: p => { this.listSheet = p; }, hide: () => { this.listSheet = null; } });
      Nav.register('settings', { show: () => { this.settingsOpen = true; }, hide: () => { this.settingsOpen = false; } });
      Nav.register('history', { show: () => { this.historyOpen = true; }, hide: () => { this.historyOpen = false; } });

      // фильтр ленты запоминается per-user; восстановление — в sync при первом me
      this.$watch('personFilter', v => {
        if (!this.me) return;
        try { localStorage.setItem('berus-filter-' + this.me.id, v); } catch (e) {}
      });

      // вкладка — из состояния истории: назад из дел/календаря/списков → «Главная».
      // Прямое присваивание (без goTab), чтобы не было ре-ентранса и записей.
      Nav.onTab(t => { this.tab = t; });

      // тема
      this.themeMode = window.__berusThemeMode || 'system';
      try { this.themeMode = localStorage.getItem('berus-theme') || this.themeMode; } catch (e) {}
      this._mq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
      if (this._mq) {
        const onMq = () => { if (this.themeMode === 'system') this.applyTheme(); };
        if (this._mq.addEventListener) this._mq.addEventListener('change', onMq);
        else this._mq.addListener(onMq);
      }
      this.applyTheme();

      if ('serviceWorker' in navigator) {
        try { await navigator.serviceWorker.register('/sw.js'); }
        catch (e) { console.warn('SW не зарегистрирован:', e); }
        navigator.serviceWorker.addEventListener('message', ev => {
          if (ev.data && ev.data.type === 'sync' && this.me) this.sync();
        });
      }

      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && this.me) this.sync();
      });
      window.addEventListener('focus', () => { if (this.me) this.sync(); });
      setInterval(() => {
        this.now = new Date();
        if (this.me && document.visibilityState === 'visible') this.sync();
      }, 30000);

      try {
        const r = await fetch('/api/me', { credentials: 'same-origin' });
        if (r.ok) { this.me = await r.json(); await this.afterLogin(); }
      } catch (e) { /* офлайн — покажем форму входа */ }
      finally { this.hideBoot(); }  // ровно один раз, в т.ч. офлайн и при ошибке
    },

    hideBoot() {
      if (window.__hideBoot) { window.__hideBoot(); return; }
      // страховка на случай старого index.html без инлайн-скрипта
      const el = document.getElementById('boot-splash');
      if (!el || el.dataset.hidden) return;
      el.dataset.hidden = '1';
      el.classList.add('hide');
      setTimeout(() => el.remove(), 300);
    },

    async afterLogin() {
      await this.sync();
      if (this.pendingTab) {
        const t = this.pendingTab;
        this.pendingTab = null;
        this.goTab(t);
      }
      try {
        const cfg = await this.api('GET', '/api/config');
        this.tz = cfg.tz;
        this.checkBuild(cfg.build);
      } catch (e) { /* не критично */ }
      if (this.push.permission === 'granted') {
        try { await this.subscribePush(); } catch (e) { console.warn('push:', e); }
      }
    },

    // самолечение при рассинхроне версий: один раз за сессию (guard в
    // sessionStorage), без цикла; после reload guard не даёт повториться
    checkBuild(serverBuild) {
      try {
        if (!serverBuild || serverBuild === BUILD) { sessionStorage.removeItem('berus-build-reload'); return; }
        if (sessionStorage.getItem('berus-build-reload')) return;
        sessionStorage.setItem('berus-build-reload', '1');
      } catch (e) { return; }
      (async () => {
        try {
          if ('serviceWorker' in navigator) {
            const regs = await navigator.serviceWorker.getRegistrations();
            await Promise.all(regs.map(r => r.unregister()));
          }
          if ('caches' in window) {
            const keys = await caches.keys();
            await Promise.all(keys.map(k => caches.delete(k)));
          }
        } catch (e) { /* всё равно перезагружаемся */ }
        location.reload();
      })();
    },

    // ------------------------------------------------------------------ тема
    applyTheme() {
      const dark = this.themeMode === 'dark' || (this.themeMode === 'system' && this._mq && this._mq.matches);
      document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
      const meta = document.getElementById('meta-theme');
      if (meta) meta.setAttribute('content', dark ? '#12141c' : '#4f46e5');
    },
    setTheme(mode) {
      this.themeMode = mode;
      try { localStorage.setItem('berus-theme', mode); } catch (e) {}
      this.applyTheme();
    },

    // ------------------------------------------------------------------- api
    async api(method, path, body) {
      let r;
      try {
        r = await fetch(path, {
          method,
          credentials: 'same-origin',
          headers: body !== undefined ? { 'Content-Type': 'application/json' } : {},
          body: body !== undefined ? JSON.stringify(body) : undefined,
        });
      } catch (e) {
        this.online = false;
        throw new Error('Нет связи с сервером');
      }
      if (r.status === 401) {
        this.me = null;
        throw new Error('Сессия истекла — войдите снова');
      }
      if (!r.ok) {
        const data = await r.json().catch(() => ({}));
        throw new Error(data.detail || `Ошибка ${r.status}`);
      }
      this.online = true;
      return r.status === 204 ? null : r.json();
    },

    async sync() {
      try {
        const r = await fetch('/api/sync', { credentials: 'same-origin' });
        if (r.status === 401) { this.me = null; return; }
        if (!r.ok) throw new Error();
        const d = await r.json();
        this.me = d.me; this.users = d.users; this.lists = d.lists;
        this.notes = d.notes; this.items = d.items; this.shopping = d.shopping;
        this.push.subs = d.push_subs;
        this.online = true;
        this.now = new Date();
        if (this.me && !this._filterRestored) {
          this._filterRestored = true;  // один раз за сессию, дальше выбор пользователя не перетираем
          try {
            const v = localStorage.getItem('berus-filter-' + this.me.id);
            if (v === 'all' || v === 'mine') this.personFilter = v;
            else if (v !== null && d.users.some(u => u.id === Number(v))) this.personFilter = Number(v);
          } catch (e) {}
        }
        if (this.shopListId === null || !this.shopLists.some(l => l.id === this.shopListId)) {
          this.shopListId = this.shopLists.length ? this.shopLists[0].id : null;
        }
        if (this.pendingItem) {
          const id = this.pendingItem;
          this.pendingItem = null;
          const it = this.items.find(i => i.id === id) || this.shopping.find(i => i.id === id);
          if (it) this.openItem(it);
          else this.showToast('Задача не найдена или недоступна');
        }
        this.updateBadge();  // после каждого sync (в т.ч. после завершения задачи)
      } catch (e) { this.online = false; }
    },

    // счётчик на иконке приложения (Badging API) = личные срочные задачи
    updateBadge() {
      try {
        const n = this.myUrgentCount;
        if (n > 0) {
          if (!navigator.setAppBadge) return;
          const p = navigator.setAppBadge(n);
          if (p && p.catch) p.catch(() => {});
        } else {
          if (!navigator.clearAppBadge) return;
          const p = navigator.clearAppBadge();
          if (p && p.catch) p.catch(() => {});
        }
      } catch (e) {}
    },

    showToast(msg, action) {
      this.toast = msg;
      this.toastAction = action || null;
      clearTimeout(this._toastTimer);
      this._toastTimer = setTimeout(() => { this.toast = null; this.toastAction = null; },
                                    action ? 4000 : 3000);
    },

    // ------------------------------------------------------- хлопушка / вибро
    // координаты залпа: центр нажатого элемента; без event — низ по центру.
    // ВАЖНО: вызывать до первого await — currentTarget жив только во время dispatch
    burstPoint(ev) {
      if (ev && ev.currentTarget && ev.currentTarget.getBoundingClientRect) {
        const r = ev.currentTarget.getBoundingClientRect();
        return [r.left + r.width / 2, r.top + r.height / 2];
      }
      return [window.innerWidth / 2, window.innerHeight - 90];
    },

    burst(x, y, big) {
      try {
        if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
        if (this._bursts >= 2) return;  // не более двух одновременных залпов
        const box = document.createElement('div');
        box.className = 'confetti';
        const colors = ['#4f46e5', '#22c55e', '#f59e0b', '#ec4899', '#3b82f6', '#f97316'];
        const n = big ? 28 + Math.floor(Math.random() * 9) : 14 + Math.floor(Math.random() * 5);
        for (let i = 0; i < n; i++) {
          const p = document.createElement('div');
          p.className = 'confetti-piece';
          const size = 6 + Math.random() * 4;
          const ang = Math.random() * Math.PI * 2;
          const dist = (big ? 100 : 60) + Math.random() * (big ? 120 : 80);
          p.style.left = `${x}px`;
          p.style.top = `${y}px`;
          p.style.width = `${size}px`;
          p.style.height = `${size}px`;
          p.style.background = colors[i % colors.length];
          if (Math.random() < 0.5) p.style.borderRadius = '50%';  // квадрат/круг
          p.style.setProperty('--dx', `${Math.cos(ang) * dist}px`);
          p.style.setProperty('--dy', `${Math.sin(ang) * dist - (big ? 70 : 45)}px`);
          p.style.setProperty('--rot', `${Math.round(Math.random() * 720 - 360)}deg`);
          box.appendChild(p);
        }
        document.body.appendChild(box);
        this._bursts += 1;
        setTimeout(() => { box.remove(); this._bursts -= 1; }, 850);
      } catch (e) { /* украшение не должно ломать действие */ }
    },

    buzz(pattern) {
      try { navigator.vibrate?.(pattern); } catch (e) {}
    },

    // отмена завершения из тоста: возвращаем статус, у повторяющейся — и дату
    async undoDone(id, repeat, prevDue) {
      try {
        const updated = await this.api('POST', `/api/items/${id}/done`, { done: false });
        if (repeat !== 'none' && prevDue && updated && updated.due_at !== prevDue) {
          await this.api('PATCH', `/api/items/${id}`, { due_at: prevDue });
        }
        await this.sync();
      } catch (e) { this.showToast(e.message); }
    },

    // ------------------------------------------------------- оверлеи / назад
    closeOverlay() { Nav.back(); },  // скрытие выполнит popstate
    overlayTap() {
      // у открытых форм случайный тап по фону не должен терять черновик
      const formOpen = this.quick || this.noteSheet || this.listSheet
        || (this.sheet && this.sheet.mode === 'edit');
      if (formOpen) {
        const el = document.activeElement;
        if (el && typeof el.blur === 'function') el.blur();
        return;
      }
      this.closeOverlay();
    },
    swipeStart(e) {
      // центрированная карточка просмотра — без свайпа: крестик/тап по затемнению
      if (this.sheet && this.sheet.mode === 'view') return;
      this._swipeY = e.touches[0].clientY; this._swipeEl = e.currentTarget;
    },
    swipeEnd(e) {
      if (this._swipeY === null) return;
      const dy = e.changedTouches[0].clientY - this._swipeY;
      const el = this._swipeEl;
      this._swipeY = null; this._swipeEl = null;
      if (dy > 70 && el && el.scrollTop <= 0) this.closeOverlay();
    },
    openSettings() { this.settingsOpen = true; Nav.open('settings', null); },
    openHistory() { this.historyOpen = true; Nav.open('history', null); },

    // единственный способ переключения вкладок по таббару:
    // корень = «Главная», не-«Главная» вкладка — ровно одна запись над корнем
    goTab(tab) {
      if (tab === this.tab) return;
      if (tab === 'calendar' && !this.selectedDay) this.selectedDay = localDateStr(new Date());
      if (tab === 'home') {
        history.back();  // снимаем запись вкладки; переключение сделает onPop
      } else if (this.tab === 'home') {
        Nav.setTab(tab);
        history.pushState(Nav.currentState(), '', location.pathname);
        this.tab = tab;
      } else {
        // tasks <-> calendar <-> shopping: запись не плодим
        Nav.setTab(tab);
        history.replaceState(Nav.currentState(), '', location.pathname);
        this.tab = tab;
      }
    },

    // ------------------------------------------------------------------ вход
    async doLogin() {
      this.loginForm.busy = true; this.loginForm.error = '';
      try {
        this.me = await this.api('POST', '/api/login', {
          login: this.loginForm.login, password: this.loginForm.password,
        });
        this.loginForm.password = '';
        await this.afterLogin();
      } catch (e) { this.loginForm.error = e.message; }
      this.loginForm.busy = false;
    },

    async doLogout() {
      try { await this.api('POST', '/api/logout'); } catch (e) { /* всё равно выходим */ }
      this.settingsOpen = false;
      Nav.initRoot();  // после выхода корень — «Главная»
      this.tab = 'home';
      this.me = null;
      this._filterRestored = false;  // следующий вход восстановит фильтр уже своего пользователя
      this.users = []; this.lists = []; this.notes = []; this.items = []; this.shopping = [];
    },

    async changePassword() {
      if ((this.pwForm.new || '').length < 4) { this.showToast('Новый пароль слишком короткий'); return; }
      try {
        await this.api('POST', '/api/me/password', {
          old_password: this.pwForm.old, new_password: this.pwForm.new,
        });
        this.pwForm = { old: '', new: '' };
        this.showToast('Пароль изменён');
      } catch (e) { this.showToast(e.message); }
    },

    async addUser() {
      try {
        await this.api('POST', '/api/users', this.userForm);
        this.userForm = { name: '', login: '', password: '' };
        await this.sync();
        this.showToast('Член семьи добавлен');
      } catch (e) { this.showToast(e.message); }
    },

    async resetUserPassword(u) {
      if ((this.resetPassword || '').length < 4) { this.showToast('Пароль слишком короткий'); return; }
      try {
        await this.api('POST', `/api/users/${u.id}/password`, { password: this.resetPassword });
        this.resetUserId = null; this.resetPassword = '';
        this.showToast(`Пароль для ${u.name} сброшен`);
      } catch (e) { this.showToast(e.message); }
    },

    async toggleAssignable(u) {
      try {
        await this.api('PATCH', `/api/users/${u.id}`, { assignable: !u.assignable });
        await this.sync();
      } catch (e) { this.showToast(e.message); }
    },

    // ---------------------------------------------------- планирование недели
    get planningHours() {
      return Array.from({ length: 24 }, (_, h) => ({ value: h, label: `${pad(h)}:00` }));
    },
    async savePlanning(patch) {
      try {
        await this.api('PATCH', '/api/me/planning', patch);
        await this.sync();
      } catch (e) { this.showToast(e.message); }
    },
    async saveReminders(patch) {
      try {
        await this.api('PATCH', '/api/me/reminders', patch);
        await this.sync();
      } catch (e) { this.showToast(e.message); }
    },

    // ------------------------------------------------------------------ пуш
    get pushStatusText() {
      if (this.push.permission === 'unsupported') return 'Браузер не поддерживает web push';
      if (this.push.permission === 'denied') return 'Заблокированы в настройках браузера';
      if (this.push.permission === 'default') return 'Разрешение ещё не запрошено';
      return this.push.subs.length
        ? `Включены · устройств: ${this.push.subs.length}`
        : 'Разрешены, но подписка не оформлена';
    },

    async enablePush() {
      if (!('Notification' in window) || !('serviceWorker' in navigator) || !('PushManager' in window)) {
        this.showToast('Браузер не поддерживает web push'); return;
      }
      let perm;
      try { perm = await Notification.requestPermission(); }  // жест пользователя!
      catch (e) { this.showToast('Не удалось запросить разрешение'); return; }
      this.push.permission = perm;
      if (perm === 'granted') {
        try { await this.subscribePush(); this.showToast('Уведомления включены'); }
        catch (e) { this.showToast('Не удалось подписаться: ' + e.message); }
      } else if (perm === 'denied') {
        this.showToast('Уведомления заблокированы — разрешите их в настройках сайта');
      }
    },

    async subscribePush() {
      const reg = await navigator.serviceWorker.ready;
      const { public_key } = await this.api('GET', '/api/push/key');
      let sub = await reg.pushManager.getSubscription();
      if (!sub) {
        sub = await reg.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: urlBase64ToUint8Array(public_key),
        });
      }
      const j = sub.toJSON();
      await this.api('POST', '/api/push/subscribe', {
        endpoint: j.endpoint, keys: j.keys, label: this.deviceLabel(),
      });
      await this.sync();
    },

    deviceLabel() {
      const ua = navigator.userAgent;
      let browser = 'Браузер';
      if (/YaBrowser\//.test(ua)) browser = 'Яндекс Браузер';
      else if (/SamsungBrowser\//.test(ua)) browser = 'Samsung Internet';
      else if (/Firefox\//.test(ua)) browser = 'Firefox';
      else if (/Edg\//.test(ua)) browser = 'Edge';
      else if (/OPR\//.test(ua)) browser = 'Opera';
      else if (/Chrome\//.test(ua)) browser = 'Chrome';
      const model = ua.match(/Android[^;]*;\s*([^;)]+?)(?:\s+Build\/[^)]*)?\)/);
      const android = ua.match(/Android\s([\d.]+)/);
      const device = model ? model[1].trim() : (android ? 'Android ' + android[1] : 'Устройство');
      return `${device} · ${browser}`;
    },

    async testPush() {
      try {
        const r = await this.api('POST', '/api/push/test');
        this.showToast(`Отправлено на устройств: ${r.sent}`);
      } catch (e) { this.showToast(e.message); }
    },

    async removeSub(s) {
      try {
        await this.api('DELETE', `/api/push/subs/${s.id}`);
        if ('serviceWorker' in navigator) {
          const reg = await navigator.serviceWorker.ready;
          const sub = await reg.pushManager.getSubscription();
          if (sub && sub.endpoint === s.endpoint) await sub.unsubscribe();
        }
        await this.sync();
        this.showToast('Устройство удалено');
      } catch (e) { this.showToast(e.message); }
    },

    // ------------------------------------------------------------- вычисляемое
    get taskLists() { return this.lists.filter(l => l.type === 'tasks'); },
    get shopLists() { return this.lists.filter(l => l.type === 'shopping'); },
    get activeShopList() { return this.shopLists.find(l => l.id === this.shopListId) || null; },
    get shownNotes() { return this.notes; },  // на Главной видны все записки
    get assignableUsers() { return this.users.filter(u => u.assignable); },
    get sheetAssigneeOptions() {
      const base = this.assignableUsers;
      // существующий исполнитель, скрытый флагом, остаётся видимым в шторке
      if (this.sheet && this.sheet.assigned_to != null && !base.some(u => u.id === this.sheet.assigned_to)) {
        const u = this.users.find(x => x.id === this.sheet.assigned_to);
        if (u) return base.concat([u]);
      }
      return base;
    },
    get sheetCanEdit() {
      if (!this.sheet || !this.me) return false;
      if (this.sheet.list_type === 'shopping') return true;
      return this.me.id === this.sheet.created_by || this.me.id === this.sheet.assigned_to;
    },
    // «Спасибо» — автору задачи, которую выполнил кто-то другой, не позже суток.
    // Окно в сутки нужно и повторяющейся задаче: статус снова open, но done_at свежий
    get sheetCanThank() {
      const s = this.sheet;
      if (!s || !this.me) return false;
      return s.kind === 'task' && s.list_type !== 'shopping'
        && s.created_by === this.me.id
        && s.done_by && s.done_by !== this.me.id && s.done_at
        && !s.thanksSent
        && (this.now - new Date(s.done_at)) < 24 * 3600 * 1000;
    },

    personMatch(it) {
      if (!this.me) return false;
      if (this.personFilter === 'all') return true;
      if (this.personFilter === 'mine') return it.assigned_to === this.me.id;
      return it.assigned_to === this.personFilter;
    },

    get feedSections() {
      const now = this.now;
      const today = localDateStr(now);
      const overdue = [], todayItems = [], later = [], nodate = [];
      for (const it of this.items) {
        if (it.kind !== 'task' || it.status !== 'open' || !this.personMatch(it)) continue;
        if (!it.due_at) { nodate.push(it); continue; }
        const d = new Date(it.due_at);
        const ds = localDateStr(d);
        // v0.4: задача — только день; «весь день» просрочен, лишь когда день прошёл
        if (it.is_all_day ? ds < today : d < now) overdue.push(it);
        else if (ds === today) todayItems.push(it);
        else later.push(it);
      }
      const cmp = (a, b) => (a.due_at || '').localeCompare(b.due_at || '') || a.id - b.id;
      overdue.sort(cmp); todayItems.sort(cmp); later.sort(cmp);
      nodate.sort((a, b) => b.id - a.id);
      return [
        { key: 'overdue', title: 'Просрочено', items: overdue },
        { key: 'today', title: 'Сегодня', items: todayItems },
        { key: 'later', title: 'Позже', items: later },
        { key: 'nodate', title: 'Без даты', items: nodate },
      ];
    },

    get feedCount() { return this.feedSections.reduce((n, s) => n + s.items.length, 0); },

    // выполнено сегодня (локальный день браузера), с учётом фильтра персоны
    get doneTodayCount() {
      const today = localDateStr(this.now);
      return this.items.filter(it => it.kind === 'task' && it.status === 'done'
        && it.done_at && localDateStr(new Date(it.done_at)) === today
        && this.personMatch(it)).length;
    },

    // личные срочные: мои открытые задачи из «Просрочено»/«Сегодня».
    // Каждый пункт классифицируется один раз (сначала overdue, как в feedSections)
    get myUrgentItems() {
      if (!this.me) return [];
      const now = this.now, today = localDateStr(now);
      const out = [];
      for (const it of this.items) {
        if (it.kind !== 'task' || it.status !== 'open'
            || it.assigned_to !== this.me.id || !it.due_at) continue;
        const d = new Date(it.due_at);
        const ds = localDateStr(d);
        const overdue = it.is_all_day ? ds < today : d < now;
        if (overdue || ds === today) out.push({ it, overdue });
      }
      return out;
    },
    get myOverdueCount() { return this.myUrgentItems.filter(x => x.overdue).length; },
    get myTodayCount() { return this.myUrgentItems.filter(x => !x.overdue).length; },
    get myUrgentCount() { return this.myUrgentItems.length; },
    get greetingText() {
      const n = this.myTodayCount, m = this.myOverdueCount;
      let s = `Тебе на сегодня: ${n} ${pluralRu(n, 'дело', 'дела', 'дел')}`;
      if (m > 0) s += ` · просрочено ${m} ${pluralRu(m, 'дело', 'дела', 'дел')}`;
      return s;
    },

    // ---------------------------------------------------------------- главная
    // открытые дела: сначала со сроком (по возрастанию), затем без срока
    get homeTasksAll() {
      return this.items
        .filter(it => it.kind === 'task' && it.status === 'open')
        .sort((a, b) => (a.due_at ? 0 : 1) - (b.due_at ? 0 : 1)
          || String(a.due_at || '').localeCompare(String(b.due_at || '')) || a.id - b.id);
    },
    get homeTasks() { return this.homeTasksAll.slice(0, HOME_LIMITS.tasks); },
    get homeTasksTotal() { return this.homeTasksAll.length; },
    // предстоящие события: весь день — по дате, точные — по моменту времени
    get homeEventsAll() {
      return this.items
        .filter(it => it.kind === 'event' && it.due_at && (
          it.is_all_day ? localDateStr(new Date(it.due_at)) >= localDateStr(this.now)
                        : new Date(it.due_at) >= this.now))
        .sort((a, b) => String(a.due_at).localeCompare(String(b.due_at)) || a.id - b.id);
    },
    get homeEvents() { return this.homeEventsAll.slice(0, HOME_LIMITS.events); },
    get homeEventsTotal() { return this.homeEventsAll.length; },
    get homeLists() { return this.shopLists.slice(0, HOME_LIMITS.lists); },
    get homeListsTotal() { return this.shopLists.length; },
    shopOpenCount(listId) {
      return this.shopping.filter(it => it.list_id === listId && it.status !== 'done').length;
    },

    // история выполненных: только задачи со статусом done (без покупок/событий);
    // журнал не ведём — это срез текущего состояния items
    get doneItems() {
      return this.items
        .filter(it => it.kind === 'task' && it.status === 'done')
        .sort((a, b) => String(b.done_at || '').localeCompare(String(a.done_at || '')) || b.id - a.id);
    },
    get historyCount() { return this.doneItems.length; },

    get calTitle() {
      return `${MONTHS_FULL[this.calCursor.getMonth()]} ${this.calCursor.getFullYear()}`;
    },

    get calCells() {
      const cursor = this.calCursor;
      const first = new Date(cursor.getFullYear(), cursor.getMonth(), 1);
      const start = new Date(first);
      start.setDate(1 - ((first.getDay() + 6) % 7));  // неделя с понедельника
      const byDate = {};
      for (const it of this.items) {
        if (!it.due_at) continue;
        const ds = localDateStr(new Date(it.due_at));
        (byDate[ds] = byDate[ds] || []).push(it);
      }
      const today = localDateStr(this.now);
      const cells = [];
      for (let i = 0; i < 42; i++) {
        const d = new Date(start.getFullYear(), start.getMonth(), start.getDate() + i);
        const ds = localDateStr(d);
        const dayItems = byDate[ds] || [];
        cells.push({
          ds, day: d.getDate(),
          inMonth: d.getMonth() === cursor.getMonth(),
          today: ds === today,
          count: dayItems.length,
          dots: dayItems.slice(0, 3).map(it => ({
            color: it.kind === 'event' ? '#6366f1' : (it.assigned_to_color || '#9ca3af'),
            past: this.isPastEvent(it) || it.status === 'done',
          })),
        });
      }
      return cells;
    },

    get dayItems() {
      if (!this.selectedDay) return [];
      return this.items
        .filter(it => it.due_at && localDateStr(new Date(it.due_at)) === this.selectedDay)
        .sort((a, b) => (b.is_all_day - a.is_all_day) || (a.due_at || '').localeCompare(b.due_at || '') || a.id - b.id);
    },

    get shopItems() {
      return this.shopping
        .filter(it => it.list_id === this.shopListId)
        .sort((a, b) => (a.status === 'done') - (b.status === 'done') || a.id - b.id);
    },
    get shopDoneCount() { return this.shopItems.filter(it => it.status === 'done').length; },
    get shopCountText() {
      const total = this.shopItems.length;
      return total ? `${total - this.shopDoneCount} из ${total} осталось` : '';
    },

    isPastEvent(it) {
      return it.kind === 'event' && it.repeat === 'none' && it.due_at && new Date(it.due_at) < this.now;
    },

    // ------------------------------------------------------------- форматтеры
    fmtDue(it) {
      if (!it.due_at) return '';
      const d = new Date(it.due_at);
      const ds = localDateStr(d);
      const today = localDateStr(this.now);
      const tomorrow = localDateStr(new Date(this.now.getFullYear(), this.now.getMonth(), this.now.getDate() + 1));
      if (it.is_all_day) {
        if (ds === today) return 'сегодня';
        if (ds === tomorrow) return 'завтра';
        return `${d.getDate()} ${MONTHS_SHORT[d.getMonth()]}`;
      }
      const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
      if (ds === today) return `сегодня ${time}`;
      if (ds === tomorrow) return `завтра ${time}`;
      return `${d.getDate()} ${MONTHS_SHORT[d.getMonth()]}, ${time}`;
    },
    fmtTime(it) {
      const d = new Date(it.due_at);
      return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    },
    // повтор для карточки просмотра (форма шторки: repeat_interval + repeat_unit)
    fmtRepeat(form) {
      if (form.repeat === 'daily') return 'ежедневно';
      if (form.repeat === 'weekly') {
        const ds = (form.repeat_weekdays || []).slice().sort((a, b) => a - b).map(i => WEEKDAYS[i]);
        return ds.length ? 'еженедельно: ' + ds.join(', ') : 'еженедельно';
      }
      if (form.repeat === 'monthly') return 'ежемесячно';
      if (form.repeat === 'interval') {
        const n = Number(form.repeat_interval) || 0;
        if (form.repeat_unit === 'weeks') {
          return n === 1 ? 'каждую неделю' : `каждые ${n} ${pluralRu(n, 'неделю', 'недели', 'недель')}`;
        }
        return n === 1 ? 'каждый день' : `каждые ${n} ${pluralRu(n, 'день', 'дня', 'дней')}`;
      }
      return '';
    },
    fmtDateTime(iso) {
      if (!iso) return '';
      return new Date(iso).toLocaleString('ru-RU', {
        day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
      });
    },
    fmtDayTitle(ds) {
      if (!ds) return '';
      const [y, m, d] = ds.split('-').map(Number);
      return new Date(y, m - 1, d).toLocaleDateString('ru-RU', {
        weekday: 'short', day: 'numeric', month: 'long',
      });
    },
    visLabel(obj) {
      if (obj.visibility === 'everyone') return 'всем';
      if (obj.visibility === 'private') return 'только мне';
      const names = (obj.shared_with || [])
        .map(id => (this.users.find(u => u.id === id) || {}).name)
        .filter(Boolean);
      return 'выбранным: ' + (names.join(', ') || '—');
    },

    // --------------------------------------------------------------- календарь
    calPrev() { this.calCursor = new Date(this.calCursor.getFullYear(), this.calCursor.getMonth() - 1, 1); },
    calNext() { this.calCursor = new Date(this.calCursor.getFullYear(), this.calCursor.getMonth() + 1, 1); },
    calToday() {
      this.calCursor = new Date(); this.calCursor.setDate(1);
      this.selectedDay = localDateStr(new Date());
    },
    selectDay(ds) { this.selectedDay = this.selectedDay === ds ? null : ds; },

    // ------------------------------------------------------------ шторка задачи
    buildSheet(it) {
      const due = it.due_at ? new Date(it.due_at) : null;
      const offset = it.remind_offset_min;
      const presets = ['0', '15', '60', '1440'];
      // interval раскладываем на число + единицу: кратные 7 дням — недели
      const ivDays = it.repeat_interval_days || 0;
      const ivWeeks = it.repeat === 'interval' && ivDays > 0 && ivDays % 7 === 0;
      return {
        mode: 'view',  // v0.3: карточка открывается просмотром, правка — по кнопке
        id: it.id, kind: it.kind, title: it.title, description: it.description || '',
        assigned_to: it.assigned_to, visibility: it.visibility,
        assigned_to_name: it.assigned_to_name, assigned_to_color: it.assigned_to_color,
        due_at: it.due_at,
        shared_with: [...(it.shared_with || [])], list_id: it.list_id,
        created_by: it.created_by, list_type: it.list_type,
        due_date: due ? localDateStr(due) : '',
        // v0.4: у задачи времени нет — поле пустое (при смене типа станет 09:00)
        due_time: due && it.kind !== 'task' ? `${pad(due.getHours())}:${pad(due.getMinutes())}` : '',
        is_all_day: !!it.is_all_day,
        remind: (offset === null || offset === undefined) ? 'none'
          : (presets.includes(String(offset)) ? String(offset) : 'custom'),
        remind_custom_min: offset ?? 60,
        repeat: it.repeat, repeat_weekdays: [...(it.repeat_weekdays || [])],
        repeat_interval: it.repeat === 'interval' ? (ivWeeks ? ivDays / 7 : (ivDays || 1)) : 1,
        repeat_unit: ivWeeks ? 'weeks' : 'days',
        status: it.status, done_by: it.done_by, done_by_name: it.done_by_name,
        done_at: it.done_at,
        thanksSent: false,  // локальный флаг: кнопка исчезает до переоткрытия карточки
        busy: false,
      };
    },
    openItem(it) {
      this.sheet = this.buildSheet(it);
      Nav.open('item', it, '/?item=' + it.id);
    },

    composeDue(form) {
      if (!form.due_date) return null;
      // v0.4: у задачи времени нет — всегда полночь локального дня
      const time = (form.kind === 'task' || form.is_all_day) ? '00:00' : (form.due_time || '00:00');
      return new Date(`${form.due_date}T${time}:00`).toISOString();
    },
    remindOffset(form) {
      if (form.kind === 'task' || !form.due_date || form.remind === 'none') return null;
      if (form.remind === 'custom') return Number(form.remind_custom_min) || 0;
      return Number(form.remind);
    },
    // переключение задача↔событие в шторке/quick: поля и значения по семантике типа
    setFormKind(form, kind) {
      if (form.kind === kind) return;
      form.kind = kind;
      if (kind === 'task') {
        form.is_all_day = true;
        form.due_time = '';
        form.remind = 'none';
      } else {
        form.is_all_day = false;
        if (!form.due_time) form.due_time = '09:00';
        form.remind = '60';
      }
    },
    toggleShared(form, uid) {
      const i = form.shared_with.indexOf(uid);
      if (i >= 0) form.shared_with.splice(i, 1); else form.shared_with.push(uid);
    },
    toggleWeekday(form, i) {
      const at = form.repeat_weekdays.indexOf(i);
      if (at >= 0) form.repeat_weekdays.splice(at, 1); else form.repeat_weekdays.push(i);
    },

    async saveItem() {
      const s = this.sheet;
      if (!s.title.trim()) { this.showToast('Введите название'); return; }
      if (s.kind === 'event' && !s.due_date) { this.showToast('У события должна быть дата'); return; }
      // повтор имеет смысл только при заполненной дате (оба типа)
      const hasDate = !!s.due_date;
      s.busy = true;
      try {
        await this.api('PATCH', `/api/items/${s.id}`, {
          title: s.title, kind: s.kind, description: s.description,
          assigned_to: s.assigned_to, visibility: s.visibility, shared_with: s.shared_with,
          list_id: s.list_id, due_at: this.composeDue(s), is_all_day: s.is_all_day,
          remind_offset_min: this.remindOffset(s),
          repeat: hasDate ? s.repeat : 'none',
          repeat_weekdays: hasDate && s.repeat === 'weekly' ? s.repeat_weekdays : [],
          repeat_interval_days: hasDate && s.repeat === 'interval'
            ? (Number(s.repeat_interval) || 0) * (s.repeat_unit === 'weeks' ? 7 : 1)
            : null,
        });
        await this.sync();
        if (this.sheet) {  // карточку могли закрыть во время сохранения
          const it = this.items.find(i => i.id === s.id) || this.shopping.find(i => i.id === s.id);
          if (it) {
            // карточка остаётся открытой: свежий просмотр без новой записи истории;
            // объект sheet обновляем на месте — x-if не пересоздаёт DOM
            Object.assign(this.sheet, this.buildSheet(it));
            Nav.open('item', it, '/?item=' + it.id);  // верх стека — item: replaceState
          } else {
            Nav.back();  // пункт стал недоступен — закрываем карточку
          }
        }
        this.showToast('Сохранено');
      } catch (e) { this.showToast(e.message); }
      if (this.sheet) this.sheet.busy = false;
    },

    cancelSheetEdit() {
      const s = this.sheet;
      if (!s) return;
      const it = this.items.find(i => i.id === s.id) || this.shopping.find(i => i.id === s.id);
      // несохранённые правки отбрасываются; объект тот же — без пересоздания x-if
      if (it) Object.assign(s, this.buildSheet(it));
      else Nav.back();
    },

    async deleteItem() {
      const s = this.sheet;
      if (!confirm(`Удалить «${s.title}»?`)) return;
      try {
        await this.api('DELETE', `/api/items/${s.id}`);
        Nav.back();
        await this.sync();
        this.showToast('Удалено');
      } catch (e) { this.showToast(e.message); }
    },

    async takeItem() {
      try {
        await this.api('POST', `/api/items/${this.sheet.id}/take`);
        Nav.back();
        await this.sync();
        this.showToast('Вы взялись за задачу');
      } catch (e) { this.showToast(e.message); }
    },

    async thankFromSheet() {
      const s = this.sheet;
      if (!s) return;
      try {
        await this.api('POST', `/api/items/${s.id}/thanks`);
        s.thanksSent = true;
        this.showToast('Спасибо отправлено');
      } catch (e) { this.showToast(e.message); }
    },

    async doneFromSheet(done, ev) {
      const s = this.sheet;
      const id = s.id, repeat = s.repeat, prevDue = s.due_at;
      const isTask = s.kind === 'task' && s.list_type !== 'shopping';
      const [x, y] = this.burstPoint(ev);
      try {
        await this.api('POST', `/api/items/${id}/done`, { done });
        Nav.back();
        await this.sync();
        if (done && isTask) {
          const big = this.myUrgentCount === 0;  // у me не осталось задач overdue/today
          this.burst(x, y, big);
          this.buzz(big ? [12, 40, 18] : 10);
          this.showToast(big ? 'На сегодня всё 🎉' : 'Выполнено',
            { label: 'Отменить', run: () => this.undoDone(id, repeat, prevDue) });
        } else {
          this.showToast(done ? 'Выполнено' : 'Возвращено в работу');
        }
      } catch (e) { this.showToast(e.message); }
    },

    async toggleDone(it, ev) {
      const completing = it.status !== 'done';
      const isTask = it.kind === 'task' && it.list_type !== 'shopping';
      const prevDue = it.due_at;
      const [x, y] = this.burstPoint(ev);
      try {
        await this.api('POST', `/api/items/${it.id}/done`, { done: completing });
        await this.sync();
        // хлопушка/вибро/отмена — только задачи (не покупки) и только open->done
        if (completing && isTask) {
          const big = this.myUrgentCount === 0;  // у me не осталось задач overdue/today
          this.burst(x, y, big);
          this.buzz(big ? [12, 40, 18] : 10);
          this.showToast(big ? 'На сегодня всё 🎉' : 'Выполнено',
            { label: 'Отменить', run: () => this.undoDone(it.id, it.repeat, prevDue) });
        }
      } catch (e) { this.showToast(e.message); }
    },

    async deleteHistoryItem(it) {
      if (!confirm(`Удалить «${it.title}»?`)) return;
      try {
        await this.api('DELETE', `/api/items/${it.id}`);
        await this.sync();
        this.showToast('Удалено');
      } catch (e) { this.showToast(e.message); }
    },

    // ---------------------------------------------------------- быстрое добавление
    // FAB учитывает вкладку: «Главная»/«Дела» — задача, календарь — событие
    openQuickAddContext() {
      if (this.tab === 'calendar') this.openQuickAdd(this.selectedDay || localDateStr(new Date()), 'event');
      else this.openQuickAdd();
    },

    openQuickAdd(dateStr, kind = 'task') {
      const assigned = (this.me && this.me.assignable) ? this.me.id : null;
      const mine = assigned !== null && assigned === this.me.id;
      const isTask = kind === 'task';
      this.quick = {
        title: '', kind, description: '', showDesc: false,
        assigned_to: assigned,
        visibility: mine ? 'private' : 'everyone',  // на себя — «Только мне»
        shared_with: [],
        list_id: this.taskLists.length ? this.taskLists[0].id : null,
        // v0.4: у задачи нет времени и напоминания; у события — 09:00 и «за 1 час»
        due_date: dateStr || '', due_time: !isTask && dateStr ? '09:00' : '',
        is_all_day: isTask, remind: isTask ? 'none' : '60', remind_custom_min: 60, busy: false,
        // повтор доступен обоим типам при заполненной дате; поля есть у обоих,
        // чтобы переключение вида не теряло значения
        repeat: 'none', repeat_weekdays: [], repeat_interval: 1, repeat_unit: 'days',
      };
      Nav.open('quick', this.quick);
    },

    pickQuickAssignee(uid) {
      this.quick.assigned_to = uid;
      if (!this.me) return;
      // «я» -> «Только мне»; другой или «без исполнителя» -> автоматическое
      // «Только мне» меняем на «Всем»; явный выбор пользователя не перетираем
      if (uid === this.me.id) this.quick.visibility = 'private';
      else if (this.quick.visibility === 'private') this.quick.visibility = 'everyone';
    },

    // то же правило в шторке редактирования — без расхождения с quick
    pickSheetAssignee(uid) {
      this.sheet.assigned_to = uid;
      if (!this.me) return;
      if (uid === this.me.id) this.sheet.visibility = 'private';
      else if (this.sheet.visibility === 'private') this.sheet.visibility = 'everyone';
    },

    async saveQuick() {
      const q = this.quick;
      if (!q.title.trim()) { this.showToast('Введите название'); return; }
      if (q.kind === 'event' && !q.due_date) { this.showToast('У события должна быть дата'); return; }
      // повтор имеет смысл только при заполненной дате (оба типа)
      const hasDate = !!q.due_date;
      q.busy = true;
      try {
        await this.api('POST', '/api/items', {
          title: q.title, kind: q.kind, description: q.description,
          assigned_to: q.assigned_to,
          visibility: q.visibility, shared_with: q.shared_with, list_id: q.list_id,
          due_at: this.composeDue(q), is_all_day: q.is_all_day,
          remind_offset_min: this.remindOffset(q),
          repeat: hasDate ? q.repeat : 'none',
          repeat_weekdays: hasDate && q.repeat === 'weekly' ? q.repeat_weekdays : [],
          repeat_interval_days: hasDate && q.repeat === 'interval'
            ? (Number(q.repeat_interval) || 0) * (q.repeat_unit === 'weeks' ? 7 : 1)
            : null,
        });
        Nav.back();
        await this.sync();
        this.showToast('Добавлено');
      } catch (e) { this.showToast(e.message); }
      if (this.quick) this.quick.busy = false;
    },

    // ------------------------------------------------------------------ записки
    openNote(n) {
      this.noteSheet = {
        id: n ? n.id : null,
        title: n ? n.title : '', body: n ? n.body : '',
        visibility: n ? n.visibility : 'everyone',
        shared_with: n ? [...(n.shared_with || [])] : [],
        pinned: n ? !!n.pinned : false,
        updated_by_name: n ? n.updated_by_name : null,
        updated_at: n ? n.updated_at : null,
      };
      Nav.open('note', this.noteSheet);
    },

    async saveNote() {
      const n = this.noteSheet;
      if (!n.title.trim() && !n.body.trim()) { this.showToast('Записка пуста'); return; }
      try {
        const payload = {
          title: n.title, body: n.body, visibility: n.visibility,
          shared_with: n.shared_with, pinned: n.pinned,
        };
        if (n.id) await this.api('PATCH', `/api/notes/${n.id}`, payload);
        else await this.api('POST', '/api/notes', payload);
        Nav.back();
        await this.sync();
        this.showToast('Записка сохранена');
      } catch (e) { this.showToast(e.message); }
    },

    async deleteNote() {
      if (!confirm('Удалить записку?')) return;
      try {
        await this.api('DELETE', `/api/notes/${this.noteSheet.id}`);
        Nav.back();
        await this.sync();
        this.showToast('Записка удалена');
      } catch (e) { this.showToast(e.message); }
    },

    // ------------------------------------------------------------------ списки
    openList(l, type) {
      this.listSheet = {
        id: l ? l.id : null,
        type: l ? l.type : (type || 'tasks'),
        title: l ? l.title : '',
        visibility: l ? l.visibility : 'everyone',
        shared_with: l ? [...(l.shared_with || [])] : [],
      };
      Nav.open('list', this.listSheet);
    },

    async saveList() {
      const l = this.listSheet;
      if (!l.title.trim()) { this.showToast('Введите название'); return; }
      try {
        const payload = { title: l.title, visibility: l.visibility, shared_with: l.shared_with };
        if (l.id) await this.api('PATCH', `/api/lists/${l.id}`, payload);
        else await this.api('POST', '/api/lists', { ...payload, type: l.type });
        Nav.back();
        await this.sync();
        this.showToast('Список сохранён');
      } catch (e) { this.showToast(e.message); }
    },

    async deleteList() {
      const l = this.listSheet;
      if (!confirm(`Удалить список «${l.title}» вместе со всеми пунктами?`)) return;
      try {
        await this.api('DELETE', `/api/lists/${l.id}`);
        Nav.back();
        await this.sync();
        this.showToast('Список удалён');
      } catch (e) { this.showToast(e.message); }
    },

    // ------------------------------------------------------------------ списки (покупки)
    async addShopItem() {
      const title = this.shopNewTitle.trim();
      if (!title || !this.shopListId) return;
      try {
        await this.api('POST', '/api/items', { title, list_id: this.shopListId });
        this.shopNewTitle = '';
        await this.sync();
      } catch (e) { this.showToast(e.message); }
    },

    async deleteShopItem(it) {
      if (!confirm(`Удалить «${it.title}»?`)) return;
      try {
        await this.api('DELETE', `/api/items/${it.id}`);
        await this.sync();
      } catch (e) { this.showToast(e.message); }
    },

    async clearShopDone() {
      if (!confirm(`Убрать отмеченное (${this.shopDoneCount})?`)) return;
      try {
        await this.api('DELETE', `/api/lists/${this.shopListId}/items/done`);
        await this.sync();
        this.showToast('Отмеченное убрано');
      } catch (e) { this.showToast(e.message); }
    },
  };
}
