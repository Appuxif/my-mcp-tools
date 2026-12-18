/* Floating Agent Network status HUD for a registered ChatGPT conversation.
   No conversation scraping, no MCP calls, no agent secrets in page DOM. */
(() => {
  if (globalThis.__agentNetworkHud) return;
  globalThis.__agentNetworkHud = true;

  const POLL_MS = 12000;
  const ago = value => AgentNetworkStatus.ago(value);
  const labels = {
    idle:'Ожидает', busy:'Генерация', draft:'Черновик', unknown:'Неизвестно',
    working:'В работе', blocked:'Заблокирован', done:'Завершено',
    failed:'Ошибка', pending:'В очереди', acknowledged:'Получено',
    withdrawn:'Доставка отозвана', no_recipients:'Нет получателей'
  };

  let host = null;
  let shadow = null;
  let agentId = null;
  let boundChatUrl = '';
  let mode = 'full';
  let activeTab = 'overview';
  const defaultLayout=()=>({width:null,height:null,dock:'free',widgets:{counts:true,signals:true},autoCollapse:false});
  let layout=defaultLayout();
  let themeBinding=null,themeChanged=null;
  let scrollPositions={};
  let resizing=null;
  let position = null;
  let dragging = null;
  let polling = false;
  let refreshRequested = false;
  let revealGeneration = 0;
  let observedRoute = location.href;
  let current = null;
  let viewerOpen = false;
  let viewerGeneration = 0;
  let viewerPeer = null;
  let viewerPeers = [];
  let viewerCursor = null;
  let viewerHasMore = false;
  let viewerLoading = false;
  const viewerMessageIds = new Set();

  const el = id => shadow?.getElementById(id);
  function text(id, value, title = '') {
    const node=el(id);
    if(!node) return;
    node.textContent=String(value ?? '');
    node.title=title;
  }

  function create() {
    if(host || !document.body) return;
    host=document.createElement('div');
    host.id='agent-network-hud';
    host.hidden=true;
    host.dataset.theme='dark';
    host.setAttribute('aria-label','Состояние агента Agent Network');
    shadow=host.attachShadow({mode:'closed'});
    const css=chrome.runtime.getURL('agent-hud.css');
    shadow.innerHTML=[
      '<link rel="stylesheet" href="'+chrome.runtime.getURL('ui-tokens.css')+'">',
      '<link rel="stylesheet" href="'+css+'">',
      '<section class="card" aria-label="Agent Network">',
      '  <div id="drag-handle" class="header">',
      '    <div class="logo">◈</div>',
      '    <div class="identity">',
      '      <div class="eyebrow"><span id="dot" class="dot"></span> AGENT NETWORK</div>',
      '      <div id="name" class="name">Агент</div>',
      '    </div>',
      '    <div class="actions">',
      '      <button type="button" id="hud-settings" class="icon-button" aria-label="Настройки панели" aria-expanded="false" title="Настройки панели">⚙</button>',
      '      <button type="button" id="collapse" class="icon-button" aria-label="Свернуть" title="Свернуть">−</button>',
      '      <button type="button" id="hide" class="icon-button" aria-label="Скрыть панель" title="Скрыть панель">×</button>',
      '    </div>',
      '  </div>',
      '<div id="compact-summary" class="compact-summary"><span id="compact-state">—</span> · <span id="compact-pending">—</span> входящих · <span id="compact-jobs">—</span> Jobs <span id="compact-todos"></span></div>',
      '<div id="layout-settings" class="layout-settings" hidden>',
      '  <div class="layout-actions"><button id="dock-left" type="button">Слева</button><button id="dock-right" type="button">Справа</button><button id="dock-free" type="button">Свободно</button></div>',
      '  <label>Ширина <select id="hud-width"><option value="">Авто</option><option value="320">320 px</option><option value="400">400 px</option><option value="500">500 px</option></select></label>',
      '  <label>Высота <select id="hud-height"><option value="">Авто</option><option value="360">360 px</option><option value="480">480 px</option><option value="640">640 px</option></select></label>',
      '  <label>Общая тема <select id="hud-theme"><option value="system">Системная</option><option value="dark">Тёмная</option><option value="light">Светлая</option></select></label>',
      '  <label><input id="widget-counts-toggle" type="checkbox" checked> Счётчики беседы</label>',
      '  <label><input id="widget-signals-toggle" type="checkbox" checked> Диагностика</label>',
      '  <label><input id="auto-collapse-toggle" type="checkbox"> Сворачивать при простое</label>',
      '  <div class="layout-actions"><button id="hud-reset" type="button">Сбросить положение</button><button id="hud-palette" type="button">Команды</button></div>',
      '</div>',
      '<div id="hud-command" class="layout-settings" hidden><label for="hud-command-search">Найти команду</label><input id="hud-command-search" type="search"><div id="hud-command-results"></div><button id="hud-command-close" type="button">Закрыть</button></div>',
      '<div id="hud-tabs" class="ui-tabs hud-tabs" role="tablist" aria-label="Разделы панели">',
      '<button id="tab-overview" role="tab" aria-selected="true" aria-controls="panel-overview" tabindex="0">Обзор</button>',
      '<button id="tab-chats" role="tab" aria-selected="false" aria-controls="panel-chats" tabindex="-1">Чаты</button>',
      '<button id="tab-jobs" role="tab" aria-selected="false" aria-controls="panel-jobs" tabindex="-1">Jobs <span id="jobs-tab-count" class="jobs-tab-count" aria-hidden="true" hidden></span></button>',
      '<button id="tab-todos" role="tab" aria-selected="false" aria-controls="panel-todos" tabindex="-1">TODO</button>',
      '</div>',
      '<div id="hud-body" class="body" tabindex="0" role="region" aria-label="Состояние и задачи агента">',
      '<div id="panel-overview" role="tabpanel" aria-labelledby="tab-overview">',
      '    <div class="statusline">',
      '      <span id="ui-state" class="status-pill">Подключаюсь</span>',
      '      <span id="role" class="role"></span>',
      '    </div>',
      '<div id="state-reason" class="ui-muted"></div>',
      '    <div class="task"><span class="task-label">Задача</span>',
      '      <span id="task" class="task-text">—</span></div>',
      '<div class="task-progress"><span id="overview-todo-label">TODO · —</span><progress id="overview-todo-progress" class="ui-progress" max="1" value="0" aria-label="Прогресс TODO"></progress></div>',
      '    <div class="stats">',
      '      <div class="stat"><strong id="pending">—</strong><small>Входящая очередь</small></div>',
      '      <div class="stat"><strong id="sent">—</strong><small>Отправлено за 24 ч</small></div>',
      '    </div>',
      '<div id="widget-counts">',
      '    <div class="section-label">ТЕКУЩАЯ БЕСЕДА CHATGPT</div>',
      '    <div class="chat-session-counts">',
      '      <div><strong id="chat-user-count">—</strong><small>Пользователь</small></div>',
      '      <div><strong id="chat-assistant-count">—</strong><small>ChatGPT</small></div>',
      '      <div><strong id="chat-total-count">—</strong><small>Всего</small></div>',
      '    </div>',
      '    <div id="chat-count-note" class="chat-count-note">Ожидание метаданных конца беседы</div>',
      '</div>',
      '    <div id="widget-signals" class="signals">',
      '      <div class="signal">MCP <strong id="mcp">—</strong></div>',
      '      <div class="signal">PUSH <strong id="push">—</strong></div>',
      '      <div class="signal">Статус <strong id="task-state">—</strong></div>',
      '      <div class="signal">Wake <strong id="wake">—</strong></div>',
      '    </div>',
      '    <section id="current-job-section" class="jobs-section" hidden>',
      '      <div class="section-label current-job-heading"><span>АКТИВНАЯ JOB</span><button id="current-job-open" type="button" class="current-job-link">Все Jobs</button></div>',
      '      <div id="current-job" class="job-list"></div>',
      '    </section>',
      '    <div id="alert" class="alert" hidden></div>',
      '</div>',
      '<div id="panel-chats" role="tabpanel" aria-labelledby="tab-chats" hidden>',
      '    <div class="section-label">ПОСЛЕДНИЕ СООБЩЕНИЯ</div>',
      '    <div class="message out"><span class="arrow">↗</span>',
      '      <span id="last-out" class="message-name">Нет сообщений</span>',
      '      <span id="last-out-time" class="message-meta"></span>',
      '    </div>',
      '    <div class="message in"><span class="arrow">↙</span>',
      '      <span id="last-in" class="message-name">Нет сообщений</span>',
      '      <span id="last-in-time" class="message-meta"></span>',
      '    </div>',
      '<button type="button" id="open-chat-viewer" class="dashboard wide">Открыть историю переписок</button>',
      '</div>',
      '<div id="panel-todos" role="tabpanel" aria-labelledby="tab-todos" hidden>',
      '    <div id="todo-row" class="jobs-section" hidden><div class="section-label">TODO · ТЕКУЩАЯ ЗАДАЧА</div>',
      '      <div id="todos" class="todo-list"></div></div>',
      '<div id="todos-empty" class="ui-muted" hidden>Нет TODO</div>',
      '</div>',
      '<div id="panel-jobs" role="tabpanel" aria-labelledby="tab-jobs" hidden>',
      '    <div id="jobs-row" class="jobs-section" hidden><div class="section-label">JOBS · АКТИВНЫЕ И ПОСЛЕДНИЕ ЦЕПОЧКИ</div>',
      '      <div id="jobs" class="job-list"></div></div>',
      '<div id="jobs-empty" class="ui-muted" hidden>Нет активных Jobs</div>',
      '</div>',
      '</div>',
      '  <div class="footer">',
      '      <div class="footer-buttons">',
      '        <button type="button" id="messages" class="dashboard" title="Переписка этого агента">✉ Чаты</button>',
      '        <button type="button" id="dashboard" class="dashboard">↗ Дашборд</button>',
      '      </div>',
      '      <span id="updated" class="timestamp">Загрузка…</span>',
      '      <button id="resize-handle" type="button" class="resize-handle" aria-label="Изменить размер панели стрелками" title="Потяните или используйте стрелки">◢</button>',
      '  </div>',
      '</section>',
      '<div id="chat-modal" class="hud-chat-modal" hidden>',
      '  <div id="chat-shade" class="hud-chat-shade"></div>',
      '  <section class="hud-chat-dialog" role="dialog" aria-modal="true" aria-labelledby="chat-title">',
      '    <div class="hud-chat-header">',
      '      <div><div class="hud-chat-overline">AGENT NETWORK · PRIVATE CHAT HISTORY</div>',
      '        <strong id="chat-title">Переписки агента</strong>',
      '        <div class="hud-chat-subtitle">Только диалоги этого агента · последние 24 часа</div>',
      '      </div>',
      '      <button type="button" id="chat-close" class="hud-chat-close" aria-label="Закрыть переписки">×</button>',
      '    </div>',
      '    <div class="hud-chat-layout">',
      '      <nav class="hud-chat-sidebar" aria-label="Собеседники">',
      '        <div class="hud-chat-side-title">Собеседники <span id="chat-peer-count">0</span></div>',
      '        <div id="chat-peers" class="hud-chat-peers">Загрузка…</div>',
      '      </nav>',
      '      <section class="hud-chat-thread" aria-label="История сообщений">',
      '        <div class="hud-chat-thread-head">',
      '          <strong id="chat-peer-title">Выберите собеседника</strong>',
      '          <button type="button" id="chat-refresh" class="hud-chat-refresh" disabled>↻ Обновить</button>',
      '        </div>',
      '        <div id="chat-scroll" class="hud-chat-scroll" tabindex="0" role="log" aria-live="off">',
      '          <button type="button" id="chat-older" class="hud-chat-older" hidden>Загрузить предыдущие</button>',
      '          <div id="chat-bubbles" class="hud-chat-bubbles"></div>',
      '        </div>',
      '        <div id="chat-info" class="hud-chat-info">Чтение без изменения ACK · TTL 24 ч</div>',
      '      </section>',
      '    </div>',
      '  </section>',
      '</div>'
    ].join('');
    document.body.appendChild(host);
    el('collapse').addEventListener('click', () =>
      changeMode(mode === 'collapsed' ? 'full' : 'collapsed'));
    el('hide').addEventListener('click', hideHud);
    el('current-job-open').addEventListener('click',()=>changeTab('jobs'));
    el('dashboard').addEventListener('click',async () => {
      try { await chrome.runtime.sendMessage({type:'network:hud-open-dashboard'}); }
      catch { text('updated','Не удалось открыть'); }
    });
    el('messages').addEventListener('click', () => void openViewer());
    el('open-chat-viewer').addEventListener('click', () => void openViewer());
    for(const tab of ['overview','chats','jobs','todos']){
      el('tab-'+tab).addEventListener('click',()=>changeTab(tab));
      el('tab-'+tab).addEventListener('keydown',event=>{
        const tabs=['overview','chats','jobs','todos'];
        const index=tabs.indexOf(tab);
        const next=event.key==='ArrowRight'?tabs[(index+1)%tabs.length]:
          event.key==='ArrowLeft'?tabs[(index+tabs.length-1)%tabs.length]:
          event.key==='Home'?tabs[0]:event.key==='End'?tabs[tabs.length-1]:null;
        if(next){event.preventDefault();event.stopPropagation();changeTab(next);el('tab-'+next).focus();}
      });
    }
    el('chat-close').addEventListener('click', closeViewer);
    el('chat-shade').addEventListener('click', closeViewer);
    el('chat-refresh').addEventListener('click', () => {
      if (viewerPeer) void selectViewerPeer(viewerPeer);
    });
    el('chat-older').addEventListener('click', () => void loadViewerPage());
    el('chat-scroll').addEventListener('scroll', () => {
      if (viewerOpen && viewerHasMore && !viewerLoading &&
          el('chat-scroll').scrollTop <= 90) void loadViewerPage();
    });
    shadow.addEventListener('keydown', event => {
      if (!viewerOpen) {
        if((event.ctrlKey||event.metaKey)&&event.key.toLowerCase()==='k'){
          event.preventDefault();event.stopPropagation();openPalette();
        }else if(event.key==='Escape'&&!el('hud-command').hidden){
          event.preventDefault();event.stopPropagation();closePalette();
        }
        return;
      }
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        closeViewer();
      } else if (event.key === 'Tab') {
        // Keep focus within the modal, not in ChatGPT's composer.
        const elements = [...el('chat-modal').querySelectorAll('button:not([disabled]),[href],input:not([disabled]),select:not([disabled]),[tabindex="0"]')].filter(node=>!node.closest('[hidden]'));
        if (!elements.length) return;
        const first = elements[0], last = elements[elements.length - 1];
        if (event.shiftKey && shadow.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && shadow.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    });
    el('hud-settings').addEventListener('click',()=>{
      const panel=el('layout-settings');
      panel.hidden=!panel.hidden;
      el('hud-settings').setAttribute('aria-expanded',String(!panel.hidden));
      if(!panel.hidden)el('hud-width').focus();
    });
    for(const dock of ['left','right','free'])el('dock-'+dock).addEventListener('click',()=>{
      layout.dock=dock;if(dock==='free')position=null;
      applyLayout();void savePreferences();
    });
    for(const key of ['width','height'])el('hud-'+key).addEventListener('change',()=>{
      layout[key]=Number(el('hud-'+key).value)||null;applyLayout();void savePreferences();
    });
    const themeRequest=async(type,extra={})=>{
      const result=await chrome.runtime.sendMessage({type,agentId,...extra});
      if(!result?.ok)throw Error(result?.error||'Theme unavailable');
      return result.theme;
    };
    themeBinding=AgentNetworkTheme.bind({
      root:host,control:el('hud-theme'),
      read:()=>themeRequest('network:hud-theme-get'),
      write:theme=>themeRequest('network:hud-theme-set',{theme}),
      subscribe:notify=>{themeChanged=notify;},
      onError:error=>{el('hud-theme').title='Не удалось применить тему: '+String(error.message||error);},
    });
    for(const widget of ['counts','signals'])el('widget-'+widget+'-toggle').addEventListener('change',()=>{
      layout.widgets[widget]=el('widget-'+widget+'-toggle').checked;applyLayout();void savePreferences();
    });
    el('auto-collapse-toggle').addEventListener('change',()=>{
      layout.autoCollapse=el('auto-collapse-toggle').checked;void savePreferences();
    });
    el('hud-reset').addEventListener('click',()=>{
      layout={...layout,width:null,height:null,dock:'free'};position=null;applyLayout();void savePreferences();
    });
    el('hud-palette').addEventListener('click',openPalette);
    el('hud-command-close').addEventListener('click',closePalette);
    el('hud-command-search').addEventListener('input',renderPalette);
    AgentNetworkStatus.bindPaletteKeys(el('hud-command-search'),el('hud-command-results'));
    el('resize-handle').addEventListener('pointerdown',event=>{
      if(event.button!==0||mode!=='full')return;
      const rect=host.getBoundingClientRect();
      resizing={id:event.pointerId,x:event.clientX,y:event.clientY,width:rect.width,height:rect.height,left:rect.left,top:rect.top};
      if(layout.dock==='free')position={x:rect.left,y:rect.top};
      event.preventDefault();el('resize-handle').setPointerCapture?.(event.pointerId);
    });
    el('resize-handle').addEventListener('keydown',event=>{
      if(!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key))return;
      const rect=host.getBoundingClientRect();
      setSize(rect.width+(event.key==='ArrowRight'?20:event.key==='ArrowLeft'?-20:0),
        rect.height+(event.key==='ArrowDown'?20:event.key==='ArrowUp'?-20:0));
      event.preventDefault();event.stopPropagation();void savePreferences();
    });
    el('drag-handle').addEventListener('pointerdown',startDrag);
    window.addEventListener('pointermove',event=>{
      if(resizing?.id===event.pointerId){
        const dx=event.clientX-resizing.x;
        setSize(resizing.width+(layout.dock==='right'?-dx:dx),resizing.height+event.clientY-resizing.y,true);
      }else moveDrag(event);
    });
    const finishPointer=event=>{
      if(resizing?.id===event.pointerId){resizing=null;applyLayout();void savePreferences();}
      else endDrag(event);
    };
    window.addEventListener('pointerup',finishPointer);
    window.addEventListener('pointercancel',finishPointer);
    window.addEventListener('resize',clampPosition);
  }

  function appendChat(parent, tag, className, value) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (value !== undefined) element.textContent = String(value);
    parent.append(element);
    return element;
  }

  function chatNotice(target, message) {
    target.replaceChildren();
    appendChat(target, 'div', 'hud-chat-empty', message);
  }

  function closeViewer() {
    if (!viewerOpen) return;
    viewerOpen = false;
    viewerGeneration++;
    viewerPeer = null;
    viewerPeers = [];
    viewerHasMore = false;
    viewerLoading = false;
    viewerMessageIds.clear();
    el('chat-modal').hidden = true;
    // Drop decrypted message text from the DOM on close or identity change.
    el('chat-bubbles').replaceChildren();
    el('chat-peers').replaceChildren();
    if (!host.hidden) el('messages').focus();
  }

  async function viewerRequest(type, fields = {}) {
    const response = await chrome.runtime.sendMessage({type, ...fields});
    if (!response?.ok) throw Error(response?.error || 'Не удалось получить историю');
    if (!viewerOpen || !agentId || response.agent_id !== agentId ||
        boundChatUrl !== location.href)
      throw Error('Агент или вкладка изменились');
    return response;
  }

  async function openViewer() {
    if (!host || host.hidden || !agentId || viewerOpen || location.href !== boundChatUrl)
      return;
    viewerOpen = true;
    const generation = ++viewerGeneration;
    viewerPeers = [];
    viewerPeer = null;
    viewerHasMore = false;
    el('chat-modal').hidden = false;
    text('chat-title', current?.name || 'Переписки агента');
    text('chat-peer-count', '0');
    text('chat-peer-title', 'Выберите собеседника');
    text('chat-info', 'Загрузка…');
    el('chat-older').hidden = true;
    el('chat-refresh').disabled = true;
    chatNotice(el('chat-peers'), 'Загрузка собеседников…');
    chatNotice(el('chat-bubbles'), 'Выберите собеседника слева.');
    el('chat-close').focus();
    try {
      const result = await viewerRequest('network:hud-conversations');
      if (!viewerOpen || viewerGeneration !== generation) return;
      viewerPeers = Array.isArray(result.items) ? result.items : [];
      text('chat-peer-count', viewerPeers.length);
      renderViewerPeers();
      if (viewerPeers.length) await selectViewerPeer(viewerPeers[0]);
      else {
        text('chat-info', 'За последние 24 часа сообщений нет');
        chatNotice(el('chat-bubbles'), 'Пока нет переписок с другими агентами.');
      }
    } catch (error) {
      if (viewerOpen && viewerGeneration === generation) {
        chatNotice(el('chat-peers'), String(error.message || error));
        text('chat-info', 'Ошибка загрузки списка');
      }
    }
  }

  function renderViewerPeers() {
    const container = el('chat-peers');
    container.replaceChildren();
    for (const peer of viewerPeers) {
      const button = appendChat(container, 'button', 'hud-chat-peer');
      button.type = 'button';
      button.setAttribute('aria-current', String(viewerPeer?.peer_id === peer.peer_id));
      appendChat(button, 'strong', '', (peer.peer_kind==='group'?'💬 ':'')+(peer.peer_name || 'Агент'));
      const note = (peer.peer_kind==='group' ? (peer.member_count||0)+' участн. · ' : '')+(peer.message_count || 0) + ' сообщ.' +
        (peer.pending_for_agent ? ' · ' + peer.pending_for_agent + ' в очереди' : '');
      appendChat(button, 'small', '', note);
      button.addEventListener('click', () => void selectViewerPeer(peer));
    }
  }

  function renderViewerBubble(message) {
    const outgoing = message.sender_id === agentId;
    const bubble = document.createElement('article');
    bubble.className = 'hud-chat-message' + (outgoing ? ' outgoing' : ' incoming');
    const heading = appendChat(bubble, 'div', 'hud-chat-msg-head');
    appendChat(heading, 'strong', '', message.sender_name || 'Агент');
    appendChat(heading, 'time', '',
      new Date(Number(message.created_at) * 1000).toLocaleString('ru-RU'));
    // Message bodies are untrusted: never parse as HTML or Markdown.
    appendChat(bubble, 'div', 'hud-chat-msg-body', message.body || '');
    appendChat(bubble, 'div', 'hud-chat-msg-status',
      outgoing && message.delivery_counts ? (message.delivery_counts.total ?
        message.delivery_counts.acknowledged+'/'+message.delivery_counts.total+' получили'+
        (message.delivery_counts.withdrawn?' · '+message.delivery_counts.withdrawn+' снято с доставки':'') :
        'Нет получателей') :
      message.status === 'acknowledged' ? '✓ Получено' :
      message.status === 'pending' ? '◷ Ожидает получения' : message.status==='history'?'История':'—');
    return bubble;
  }

  async function selectViewerPeer(peer) {
    if (!viewerOpen || !viewerPeers.some(p => p.peer_id === peer.peer_id)) return;
    viewerPeer = peer;
    viewerCursor = null;
    viewerHasMore = true;
    viewerLoading = false;
    viewerMessageIds.clear();
    viewerGeneration++;
    text('chat-peer-title', peer.peer_name || 'Агент');
    text('chat-info', 'Загрузка истории…');
    el('chat-older').hidden = true;
    el('chat-refresh').disabled = false;
    chatNotice(el('chat-bubbles'), 'Загрузка…');
    renderViewerPeers();
    await loadViewerPage(true);
  }

  async function loadViewerPage(initial = false) {
    if (!viewerOpen || !viewerPeer || viewerLoading || (!initial && !viewerHasMore)) return;
    const generation = viewerGeneration;
    viewerLoading = true;
    const peerId = viewerPeer.peer_id;
    const before = initial ? '' : viewerCursor;
    const scroll = el('chat-scroll');
    const bubbles = el('chat-bubbles');
    const previousHeight = scroll.scrollHeight;
    const previousTop = scroll.scrollTop;
    const older = el('chat-older');
    older.disabled = true;
    try {
      const data = await viewerRequest('network:hud-messages', {peerId, before, limit:30});
      if (!viewerOpen || generation !== viewerGeneration || data.peer_id !== peerId)
        return;
      if (initial) bubbles.replaceChildren();
      const nodes = [];
      for (const message of data.items || []) {
        if (viewerMessageIds.has(message.message_id)) continue;
        viewerMessageIds.add(message.message_id);
        nodes.push(renderViewerBubble(message));
      }
      if (initial) {
        bubbles.append(...nodes);
        if (!nodes.length) chatNotice(bubbles, 'Сообщений пока нет.');
        scroll.scrollTop = scroll.scrollHeight;
      } else {
        bubbles.prepend(...nodes);
        scroll.scrollTop = previousTop + scroll.scrollHeight - previousHeight;
      }
      viewerCursor = data.next_cursor || null;
      viewerHasMore = !!data.has_more;
      older.hidden = !viewerHasMore;
      text('chat-info', 'Только свои переписки · чтение без ACK · TTL 24 ч');
    } catch (error) {
      if (generation === viewerGeneration && viewerOpen) {
        text('chat-info', String(error.message || error));
        older.hidden = false; // allow retry
      }
    } finally {
      if (generation === viewerGeneration) {
        viewerLoading = false;
        older.disabled = false;
      }
    }
  }

  function setSize(width,height,preview=false){
    layout.width=Math.round(Math.min(800,Math.max(260,width)));
    layout.height=Math.round(Math.min(1000,Math.max(280,height)));
    if(preview){host.style.setProperty('--hud-width',layout.width+'px');host.style.setProperty('--hud-height',layout.height+'px');clampPosition();}
    else applyLayout();
  }
  function applyLayout(){
    host.dataset.dock=layout.dock;
    for(const key of ['width','height']){
      if(layout[key])host.style.setProperty('--hud-'+key,layout[key]+'px');
      else host.style.removeProperty('--hud-'+key);
      const control=el('hud-'+key);
      if(control.options){
        const custom=[...control.options].find(option=>option.dataset.custom==='true');
        if(custom)custom.remove();
        if(layout[key]&&![...control.options].some(option=>Number(option.value)===layout[key])){
          const option=document.createElement('option');option.value=String(layout[key]);
          option.textContent=layout[key]+' px';option.dataset.custom='true';control.append(option);
        }
      }
      control.value=String(layout[key]||'');
    }
    for(const widget of ['counts','signals']){
      el('widget-'+widget).hidden=!layout.widgets[widget];
      el('widget-'+widget+'-toggle').checked=layout.widgets[widget];
    }
    el('auto-collapse-toggle').checked=layout.autoCollapse;
    for(const dock of ['left','right','free'])
      el('dock-'+dock).setAttribute('aria-pressed',String(layout.dock===dock));
    clampPosition();
  }
  function openPalette(){
    if(mode!=='full')changeMode('full');
    el('hud-command').hidden=false;el('hud-command-search').value='';
    renderPalette();el('hud-command-search').focus();
  }
  function closePalette(){
    el('hud-command').hidden=true;el('hud-settings').focus();
  }
  function renderPalette(){
    const commands=[
      ['Обзор',()=>changeTab('overview')],['Чаты',()=>changeTab('chats')],
      ['Jobs',()=>changeTab('jobs')],['TODO',()=>changeTab('todos')],
      ['Свернуть',()=>changeMode('collapsed')],['В историю переписок',()=>void openViewer()],
      ['Закрепить слева',()=>{layout.dock='left';applyLayout();void savePreferences();}],
      ['Закрепить справа',()=>{layout.dock='right';applyLayout();void savePreferences();}],
      ['Сбросить положение',()=>{layout.dock='free';position=null;layout.width=null;layout.height=null;applyLayout();void savePreferences();}]
    ];
    const query=el('hud-command-search').value.toLocaleLowerCase();
    const target=el('hud-command-results');target.replaceChildren();
    for(const [label,action] of commands.filter(c=>c[0].toLocaleLowerCase().includes(query))){
      const button=document.createElement('button');button.type='button';button.textContent=label;
      button.addEventListener('click',()=>{closePalette();action();});target.append(button);
    }
  }

  function clampPosition() {
    if(!host) return;
    if(layout.dock!=='free'){
      host.style.left=layout.dock==='left'?'8px':'auto';
      host.style.right=layout.dock==='right'?'8px':'auto';
      host.style.setProperty('--hud-top','8px');
      return;
    }
    if(!position) {
      // Default placement is responsive CSS; remove stale inline coordinates
      // when a different agent has no saved drag position.
      host.style.right='';
      host.style.left='';
      host.style.removeProperty('--hud-top');
      return;
    }
    const preferredWidth=mode === 'collapsed' ? 270 : layout.width||(innerWidth<=600 ? 270 : 300);
    const width=Math.min(preferredWidth,Math.max(0,innerWidth-16));
    // Leave room for the header, footer and usable scroll area in full mode.
    // These values match the CSS defaults for undragged placement.
    const minVisible=mode === 'full' ? 280 : 54;
    position={
      x:Math.min(Math.max(4,position.x),Math.max(4,innerWidth-width-4)),
      y:Math.min(Math.max(4,position.y),Math.max(4,innerHeight-minVisible-4))
    };
    host.style.right='auto';
    host.style.left=position.x+'px';
    host.style.setProperty('--hud-top',position.y+'px');
  }
  function startDrag(event) {
    if(event.button !== 0 || event.target.closest('button')) return;
    const rect=host.getBoundingClientRect();
    layout.dock='free';host.dataset.dock='free';
    dragging={
      pointer:event.pointerId, clientX:event.clientX,clientY:event.clientY,
      left:rect.left,top:rect.top
    };
    event.preventDefault();
  }
  function moveDrag(event) {
    if(!dragging || event.pointerId !== dragging.pointer) return;
    position={
      x:dragging.left+event.clientX-dragging.clientX,
      y:dragging.top+event.clientY-dragging.clientY
    };
    dragging.rawX=position.x;
    clampPosition();
  }
  function endDrag(event) {
    if(!dragging || event.pointerId !== dragging.pointer) return;
    const x=dragging.rawX;
    dragging=null;
    const width=mode==='collapsed'?270:layout.width||(innerWidth<=600?270:300);
    if(Number.isFinite(x)&&Math.abs(x-4)<=16)layout.dock='left';
    else if(Number.isFinite(x)&&Math.abs(x-(innerWidth-Math.min(width,innerWidth-16)-4))<=16)
      layout.dock='right';
    applyLayout();
    void savePreferences();
  }

  function changeTab(value,save=true){
    if(!['overview','chats','jobs','todos'].includes(value))value='overview';
    if(value!==activeTab)scrollPositions[activeTab]=el('hud-body').scrollTop||0;
    activeTab=value;
    for(const tab of ['overview','chats','jobs','todos']){
      const selected=tab===value;
      el('panel-'+tab).hidden=!selected;
      el('tab-'+tab).setAttribute('aria-selected',String(selected));
      el('tab-'+tab).tabIndex=selected?0:-1;
    }
    el('hud-body').scrollTop=scrollPositions[value]||0;
    if(save)void savePreferences();
  }

  function changeMode(value,save=true) {
    mode=value;
    host.dataset.mode=value;
    if(value!=='full'){el('layout-settings').hidden=true;el('hud-command').hidden=true;el('hud-settings').setAttribute('aria-expanded','false');}
    text('collapse',value === 'collapsed' ? '▢' : '−');
    el('collapse').title=value === 'collapsed' ? 'Развернуть' : 'Свернуть';
    el('collapse').setAttribute('aria-label',el('collapse').title);
    clampPosition();
    if(save) void savePreferences();
  }
  async function loadPreferences(id) {
    position=null;layout=defaultLayout();scrollPositions={};current=null;
    applyLayout();changeTab('overview',false);changeMode('full',false);
    try {
      const response=await chrome.runtime.sendMessage({
        type:'network:hud-preferences-get',agentId:id,
      });
      if(!response?.ok) return;
      const pref=response.pref || {};
      if(id!==agentId) return;
      position=Number.isFinite(pref.x) && Number.isFinite(pref.y)
        ? {x:pref.x,y:pref.y} : null;
      layout={
        width:Number.isFinite(pref.width)?pref.width:null,height:Number.isFinite(pref.height)?pref.height:null,
        dock:['left','right','free'].includes(pref.dock)?pref.dock:'free',
        widgets:{counts:pref.widgets?.counts!==false,signals:pref.widgets?.signals!==false},
        autoCollapse:pref.autoCollapse===true,
      };
      applyLayout();
      changeTab(pref.tab||'overview',false);
      changeMode(['full','collapsed'].includes(pref.mode) ? pref.mode : 'full',false);
    } catch { /* preference is optional */ }
  }
  async function savePreferences() {
    if(!agentId) return;
    try {
      await chrome.runtime.sendMessage({
        type:'network:hud-preferences-set',agentId,
        pref:{mode,x:position?.x ?? null,y:position?.y ?? null,tab:activeTab,...layout},
      });
    } catch { /* preference is optional */ }
  }

  function message(prefix,value) {
    const peer=value?.peer || 'Нет сообщений';
    text('last-'+prefix,peer,peer);
    const delivery = prefix === 'out' && value?.status === 'acknowledged' ? ' · ✓' :
      prefix === 'out' && value?.status === 'pending' ? ' · ⏳' : '';
    text('last-'+prefix+'-time',value ? ago(value.time)+delivery : '');
    el('last-'+prefix+'-time').title=value?.status
      ? 'Доставка: '+(labels[value.status] || value.status)
      : value ? 'Статус доставки неизвестен' : '';
  }

  function draw(data) {
    const body=el('hud-body');
    const scrollTop=body.scrollTop;
    const previous=current;
    current=data;
    if(layout.autoCollapse && previous?.ui==='busy' && data.ui==='idle' &&
       mode==='full' && !viewerOpen && el('layout-settings').hidden && el('hud-command').hidden &&
       !shadow.activeElement && data.status?.taskStatus!=='working' &&
       !AgentNetworkStatus.activeJobs(data.status?.jobs).length && data.status?.pending===0)
      changeMode('collapsed');
    text('name',data.name || 'Agent Network',data.name || '');
    const status=data.status;
    const model=AgentNetworkStatus.presentation(data);
    const staleNetwork=data.active && data.connected && status?.pending>0 &&
      data.ui==='unknown' && data.network==='unknown' && data.activeRequests>0;
    text('state-reason',model.reason+' · '+model.connection+
      (staleNetwork?' · PUSH: устаревший сетевой запрос, проверяем готовность чата':''));
    text('compact-state',model.label);
    text('compact-pending',model.pending??'—');
    text('compact-jobs',status?model.runningJobs:'—');
    text('compact-todos',model.progress?' · TODO '+model.progress.done+'/'+model.progress.total:'');
    text('overview-todo-label',model.progress?'TODO '+model.progress.done+'/'+model.progress.total:'TODO · нет данных');
    el('overview-todo-progress').max=model.progress?.total||1;
    el('overview-todo-progress').value=model.progress?.done||0;
    el('overview-todo-progress').hidden=!model.progress?.total;
    text('tab-chats','Чаты'+(model.pending?' ('+model.pending+')':''));
    const activity=AgentNetworkStatus.jobActivity(status?.jobs);
    const countLabel=activity.total>99?'99+':String(activity.total);
    const description='Jobs: '+activity.jobs+' · выполняется шагов: '+activity.runningSteps+
      ' · ожидает шагов: '+activity.queuedSteps+(data.error?' · данные устарели':'');
    const jobsBadge=el('jobs-tab-count');
    jobsBadge.hidden=!activity.total;
    jobsBadge.textContent=countLabel;
    el('tab-jobs').title=description;
    el('tab-jobs').setAttribute('aria-label',description);
    const activeCount=AgentNetworkStatus.renderCurrentJob(el('current-job'),status?.jobs,
      status?.serverNow??Date.now()/1000,document,!!data.error);
    el('current-job-section').hidden=!activeCount;
    text('current-job-open',activeCount>1?'Все Jobs ('+activeCount+')':'Все Jobs');
    text('tab-todos','TODO'+(model.progress?.total?' '+model.progress.done+'/'+model.progress.total:''));
    text('role',status?.role || data.role || '');
    const ui=data.active ? data.ui || 'unknown' : 'stopped';
    const badge=el('ui-state');
    badge.textContent=model.label;
    badge.setAttribute('data-tone',model.tone);
    badge.className='status-pill'+(!data.active || data.error ? ' off' :
      ui === 'busy' || ui === 'draft' ? ' warn' : '');
    el('dot').className='dot'+(data.connected ?
      ui === 'busy' ? ' busy' : ' online' : '');
    text('pending',status ? status.pending : '—');
    text('sent',status ?
      (status.sentCountIsLowerBound ? '≥' : '')+status.sent24h : '—');
    const session=data.chatSession;
    const countText=value=>value==null?'—':(session?.gap?'≥':'')+value;
    text('chat-user-count',countText(session?.user));
    text('chat-assistant-count',countText(session?.assistant));
    text('chat-total-count',countText(session?.total));
    text('chat-count-note',session
      ? (session.late?'С начала наблюдения: ':'С привязки: ')+new Date(session.startedAt).toLocaleString()+
        (session.gap?' · возможен пропуск':'')
      : 'Ожидание метаданных конца беседы',
      'Локальный счётчик уникальных сообщений, не размер контекста в токенах');
    message('out',status?.lastOutbound);
    message('in',status?.lastInbound);
    text('task',status?.task || 'Нет задачи',status?.task || '');
    text('task-state',status ? labels[status.taskStatus] || status.taskStatus : '—');
    AgentNetworkStatus.renderTodos(el('todos'),status?.todos,document,status?.workTree);
    el('todo-row').hidden=!(status?.todos?.length||status?.workTree?.length);
    el('todos-empty').hidden=!!(status?.todos?.length||status?.workTree?.length);
    text('todos-empty',Array.isArray(status?.todos)?'Нет TODO':'TODO недоступны');
    const count=AgentNetworkStatus.renderActiveJobs(el('jobs'),status?.jobs,
      status?.serverNow??Date.now()/1000,document);
    el('jobs-row').hidden=!count;
    el('jobs-empty').hidden=!!count;
    text('jobs-empty',status?'Нет активных Jobs':'Jobs недоступны');
    const push=el('push');
    push.textContent=data.connected
      ? (labels[status?.adapter?.state] || status?.adapter?.state || 'Online')
      : 'Offline';
    push.className=data.connected ? 'good' : '';
    push.title=[data.uiReason, data.network?'Network: '+data.network:'',
      data.activeRequests!=null?'Requests: '+data.activeRequests:'',
      status?.lastWakeResult?'Wake: '+status.lastWakeResult:''].filter(Boolean).join('\n');
    text('mcp',status ? ago(status.lastMcp) : '—');
    text('wake',status ? ago(status.lastWake) : '—');
    const alert=el('alert');
    alert.hidden=!!data.loading || (!data.error && !!status);
    if(!alert.hidden) alert.textContent=data.error
      ? 'Сервер недоступен' : 'Агент не найден на сервере. Проверьте регистрацию.';
    text('updated',data.updatedAt ? (data.error?'Устарело · ':'Обновлено ')+ago(data.updatedAt/1000) : 'Загрузка…');
    if(Number.isFinite(scrollTop))body.scrollTop=scrollTop;
  }

  async function poll() {
    // A registered agent alone never authorizes display. Only an explicit
    // Show or an authorized restoration of its saved visibility does.
    if(!host || host.hidden) return;
    if(polling) {
      refreshRequested = true;
      return;
    }
    if(document.hidden) return;
    if(!location.pathname.includes('/c/')) {
      if(host) { closeViewer(); host.hidden=true; }
      return;
    }
    polling=true;
    const requestedGeneration = revealGeneration;
    try {
      const response=await chrome.runtime.sendMessage({type:'network:hud-status'});
      // A Start signal can arrive while a previous pre-registration poll is
      // in flight. Never let that stale response hide the newly shown panel.
      if (requestedGeneration !== revealGeneration) return;
      if(!response?.ok || !response.visible || response.chatUrl !== location.href) {
        if(host) { closeViewer(); host.hidden=true; }
        return;
      }
      create();
      if(!host) return;
      if(response.agentId!==agentId) {
        // Same URL can be rebound to another identity. Never carry a visible
        // HUD or its preferences across that boundary.
        suspendHud();
        return;
      }
      if(requestedGeneration!==revealGeneration || agentId!==response.agentId)return;
      if(location.href!==response.chatUrl) {
        closeViewer();
        host.hidden=true;
        return;
      }
      boundChatUrl=response.chatUrl;
      if(response.authRejected)closeViewer();
      draw(response.error && !response.authRejected && current?.agentId===response.agentId && current.status
        ? {...response,status:current.status,updatedAt:current.updatedAt}:response);
      host.hidden=false;
    } catch {
      if(host && current && requestedGeneration===revealGeneration && boundChatUrl===location.href) {
        draw({...current,error:'Network unavailable',connected:false});
      }
    } finally {
      polling=false;
      if(refreshRequested) {
        refreshRequested=false;
        void poll();
      }
    }
  }

  function suspendHud() {
    ++revealGeneration;
    if(!host)return;
    host.hidden=true;
    closeViewer();
    current=null;
    dragging=null;resizing=null;
  }

  async function persistVisibility(visible,id=agentId) {
    if(!id)return false;
    try {
      const result=await chrome.runtime.sendMessage({
        type:'network:hud-visibility-set',agentId:id,visible,
      });
      return result?.ok===true;
    } catch {return false;}
  }
  function hideHud() {
    const id=agentId;
    suspendHud();
    // Clear the durable opt-in immediately; later polls cannot reopen it.
    void persistVisibility(false,id);
  }

  async function showOnStart(message,restoring=false) {
    if (!message?.agentId || !message?.name ||
        message.chatUrl !== location.href || !location.pathname.includes('/c/'))
      return {ok:false, error:'Wrong conversation or missing agent identity'};
    const generation = ++revealGeneration;
    observedRoute=location.href;
    create();
    if (!host) return {ok:false, error:'Page is not ready'};
    if (agentId !== message.agentId || restoring) {
      closeViewer();
      agentId = message.agentId;
      position = null;
      mode='full';
      await loadPreferences(agentId);
      if (generation !== revealGeneration || location.href !== message.chatUrl)
        return {ok:false, error:'Conversation changed'};
    }
    boundChatUrl = message.chatUrl;
    void themeBinding?.refresh();
    // Restore collapsed/full mode on reload; manual Show always expands.
    if(!restoring)changeMode('full');
    draw({
      name:message.name, role:message.role || '', agentId:message.agentId,
      active:true, connected:false, ui:'unknown',
      status:null, loading:true, updatedAt:Date.now(),
    });
    host.hidden=false;
    if(!restoring)void persistVisibility(true);
    void poll();
    return {ok:true};
  }

  async function restoreHud() {
    if(document.readyState!=='complete'||!location.pathname.includes('/c/')||(host&&!host.hidden))return;
    const generation=revealGeneration,url=location.href;
    try {
      const response=await chrome.runtime.sendMessage({type:'network:hud-restore'});
      if(generation!==revealGeneration||url!==location.href||!response?.ok||!response.visible)return;
      await showOnStart(response,true);
    } catch { /* no saved visibility, or extension unavailable */ }
  }

  function routeChanged() {
    if(location.href===observedRoute)return;
    observedRoute=location.href;
    suspendHud();
    void restoreHud();
  }

  chrome.runtime.onMessage.addListener((message, _sender, respond) => {
    if(message?.type==='network:theme-changed'){
      if(host&&!host.hidden&&agentId&&boundChatUrl===location.href)themeChanged?.();
      return false;
    }
    if(message?.type==='network:ui-invalidate'){
      if(host&&!host.hidden){
        if(boundChatUrl!==location.href)routeChanged();
        else void poll();
      }
      return false;
    }
    if (message?.type !== 'network:hud-show') return false;
    void showOnStart(message)
      .then(respond)
      .catch(error => respond({ok:false,error:String(error.message || error)}));
    return true;
  });

  function start() {
    // Only restore an explicit saved opt-in, after the document finishes loading.
    if(document.readyState==='complete')void restoreHud();
    else window.addEventListener('load',()=>void restoreHud(),{once:true});
    setInterval(() => {
      if (host && !host.hidden&&!document.hidden) {void poll();void themeBinding?.refresh();}
    },POLL_MS);
    window.addEventListener('popstate',routeChanged);
    window.addEventListener('hashchange',routeChanged);
    document.addEventListener('visibilitychange',() => {
      if(!document.hidden&&host&&!host.hidden) {void poll();void themeBinding?.refresh();}
    });
    // ChatGPT SPA pushState navigation may not dispatch popstate.
    setInterval(routeChanged,1000);
  }
  if(document.readyState === 'loading')
    document.addEventListener('DOMContentLoaded',start,{once:true});
  else start();
})();
