/* Берусь — менеджер оверлеев поверх History API (без роутер-библиотек).
   Единый источник правды: фактическое скрытие/показ делает только popstate.
   Открытие -> pushState; закрытие по UI -> history.back().
   Табы: корень = «Главная»; не-«Главная» вкладка — ровно одна запись над корнем,
   назад из дел/календаря/списков возвращает на «Главную» (через onTab). */
'use strict';

window.Nav = (function () {
  const handlers = {};   // key -> { show(payload), hide() }
  const payloads = {};   // key -> последний payload (для возврата вперёд)
  let stack = [];        // ключи открытых оверлеев, снизу вверх
  let currentTab = 'home';
  let tabFn = null;      // колбэк смены вкладки из popstate

  function currentState() { return { berus: { keys: stack.slice() }, tab: currentTab }; }
  function cleanUrl() { return location.pathname; }

  function register(key, h) { handlers[key] = h; }

  // корневая запись при старте (deep-link ложится поверх неё)
  function initRoot() {
    stack = [];
    currentTab = 'home';
    history.replaceState({ berus: { keys: [] }, tab: 'home' }, '', cleanUrl());
  }

  function setTab(tab) { currentTab = tab; }
  function onTab(fn) { tabFn = fn; }

  function open(key, payload, targetUrl) {
    payloads[key] = payload;
    if (stack[stack.length - 1] === key) {
      // этот оверлей уже верхний — обновляем payload/URL без новой записи
      history.replaceState(currentState(), '', targetUrl || cleanUrl());
      return;
    }
    stack.push(key);
    history.pushState(currentState(), '', targetUrl || cleanUrl());
  }

  // закрытие по UI (крестик/сохранить/свайп/затемнение): только back(),
  // скрытие выполнит popstate — без двойного скрытия
  function back() { history.back(); }

  // переключение табов без новых записей истории
  function replaceTab() { history.replaceState(currentState(), '', cleanUrl()); }

  function onPop(e) {
    const desired = (e.state && e.state.berus && e.state.berus.keys) || [];
    // назад: закрываем верхние по одному
    while (stack.length > desired.length) {
      const k = stack.pop();
      if (handlers[k]) handlers[k].hide();
    }
    // вперёд: восстанавливаем оверлеи из payload
    for (let i = stack.length; i < desired.length; i++) {
      const k = desired[i];
      stack.push(k);
      if (handlers[k]) handlers[k].show(payloads[k]);
    }
    // вкладка — из состояния записи (корень всегда «Главная»)
    const tab = (e.state && e.state.tab) || 'home';
    currentTab = tab;
    if (tabFn) tabFn(tab);
    // на корне (desired пуст) ничего не перехватываем — назад не запираем
  }

  window.addEventListener('popstate', onPop);

  return {
    register, initRoot, open, back, replaceTab, setTab, onTab, currentState,
    get stack() { return stack.slice(); },
  };
})();
