/* Minimal, reversible ChatGPT UI adapter. No MCP calls, no conversation scraping. */
(() => {
  if (globalThis.__agentNetworkContent) return;
  globalThis.__agentNetworkContent = true;

  const editorSelectors = [
    '[data-chatgpt-composer] [data-composer-markdown][contenteditable="true"]',
    '#prompt-textarea',
    'form [contenteditable="true"][role="textbox"]',
    'form textarea',
  ];
  const stopSelectors = [
    '[data-testid="stop-button"]',
    'button[aria-label="Stop generating"]',
    'button[aria-label*="Stop"]',
    'button[aria-label*="Останов"]',
    'button[aria-label*="Прервать"]',
  ];
  const sendSelectors = [
    '#composer-submit-button',
    'button[data-testid="send-button"]',
    'button[aria-label="Send prompt"]',
    'button[aria-label="Отправить"]',
    'form button[type="submit"]',
  ];
  const one = selectors => selectors.map(s => document.querySelector(s)).find(Boolean);
  const editor = () => one(editorSelectors);
  const isGenerating = () => stopSelectors.some(s =>
    [...document.querySelectorAll(s)].some(e => e.getClientRects().length > 0));
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

  function hasComposerAttachments(input) {
    const form = input?.closest('form[data-chatgpt-composer]') ||
                 input?.closest('form');
    if (!form) return true; // unknown composer -> never risk a submission
    // ChatGPT currently renders file/image chips inside this dedicated region.
    // Treat *any* child as user context, including uploads still in progress.
    const tray = form.querySelector('[data-composer-attachments]');
    if (!tray) return true; // fail closed when the UI layout changes
    if (tray.childElementCount > 0 || tray.textContent?.trim()) return true;
    // The input can still own selected files before the tray renders them.
    if ([...form.querySelectorAll('input[type="file"]')]
          .some(el => (el.files?.length || 0) > 0)) return true;
    // Additional upload/context states outside the standard chip region.
    if (form.querySelector('[data-testid*="attachment-preview"], ' +
        '[data-testid*="upload-progress"], [aria-label*="Uploading"], ' +
        '[aria-label*="Загрузка"], [role="progressbar"]')) return true;
    return false;
  }

  const newChatPage = () => location.pathname === '/' ||
    /^\/g\/[^/]+(?:\/project)?\/?$/.test(location.pathname);
  // Match the alert itself, not a message containing quoted error text.
  // No dependence on generated CSS classes or the enabled composer.
  function conversationExhausted() {
    if (!location.pathname.includes('/c/')) return false;
    return [...document.querySelectorAll('[role="alert"]')].some(alert =>
      alert.getClientRects().length > 0 &&
      (typeof getComputedStyle!=='function' || getComputedStyle(alert).visibility==='visible') &&
      /вы достигли максимальной длины (?:этого )?(?:обсуждения|разговора|чата)|you(?:['’]ve| have) reached the maximum length (?:for|of) this (?:conversation|chat)/i
        .test(alert.textContent || ''));
  }
  let reportedLimitUrl=null;
  function reportLimit() {
    const url=location.href;
    if (reportedLimitUrl===url || !conversationExhausted()) return;
    reportedLimitUrl=url;
    // Background verifies the sender and the live tab URL before stopping.
    Promise.resolve().then(()=>chrome.runtime.sendMessage({
      type:'network:conversation-exhausted',url,
    })).then(result=>{
      if((!result?.ok || !result.stopped) && reportedLimitUrl===url) reportedLimitUrl=null;
    }).catch(()=>{if(reportedLimitUrl===url)reportedLimitUrl=null;});
  }
  function assertNotExhausted() {
    if (!conversationExhausted()) return;
    reportLimit();
    const error=Error('Conversation maximum length reached; start a new chat');
    error.code='conversation_too_large';
    throw error;
  }
  // React may render the alert long after a manual or automated submission.
  // Coalesce DOM mutations, and check again on each probe / before submit.
  if(typeof MutationObserver!=='undefined') {
    let limitTimer=null;
    const check=()=>{
      limitTimer=null;
      if(!conversationExhausted()) {reportedLimitUrl=null;return;}
      reportLimit();
    };
    const observer=new MutationObserver(()=>{
      if(limitTimer===null)limitTimer=setTimeout(check,100);
    });
    observer.observe(document.documentElement,{childList:true,subtree:true,characterData:true});
    check();
  }
  function state(allowNewChat=false) {
    if (conversationExhausted()) {
      reportLimit();
      return {state:'exhausted',reason:'conversation_too_large',url:location.href};
    }
    const input = editor();
    if (!input || (!location.pathname.includes('/c/') &&
        !(allowNewChat && newChatPage())) || document.readyState === 'loading')
      return { state: 'unknown', reason: 'no conversation or composer', url: location.href };
    if (isGenerating()) return { state: 'busy', reason: 'stop-generation control', url: location.href };
    if (hasComposerAttachments(input))
      return { state: 'draft', reason: 'attachments or upload in composer', url: location.href };
    if ((input.value ?? input.innerText ?? input.textContent ?? '').trim())
      return { state: 'draft', reason: 'composer contains user text', url: location.href };
    return { state: 'idle', reason: 'composer ready, no generation', url: location.href };
  }

  function setText(input, text) {
    input.focus();
    if (input instanceof HTMLTextAreaElement || input instanceof HTMLInputElement) {
      const setter = Object.getOwnPropertyDescriptor(
        input instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype,
        'value'
      )?.set;
      if (setter) setter.call(input, text);
      else input.value = text;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      return;
    }
    const sel = getSelection();
    const range = document.createRange();
    range.selectNodeContents(input);
    sel.removeAllRanges();
    sel.addRange(range);
    let ok = false;
    try { ok = document.execCommand('insertText', false, text); } catch {}
    if (!ok) {
      input.textContent = text;
      input.dispatchEvent(new InputEvent('input', {
        bubbles: true, inputType: 'insertText', data: text,
      }));
    }
  }

  let queueArm=null,queueTimer=null,queueTicking=false,sending=false;
  function disarmQueue(armId=null) {
    if(armId&&queueArm?.id!==armId)return;
    queueArm=null;
    if(queueTimer!==null){clearInterval(queueTimer);queueTimer=null;}
  }
  async function queueTick() {
    const arm=queueArm;
    if(!arm||queueTicking)return;
    if(location.href!==arm.url){disarmQueue(arm.id);return;}
    queueTicking=true;
    try {
      const result=await chrome.runtime.sendMessage({type:'queue:tick',armId:arm.id});
      if(!result?.ok||!result.enabled)disarmQueue(arm.id);
    } catch {
      // A temporarily suspended worker may be woken by the next tick.
    } finally {queueTicking=false;}
  }
  globalThis.addEventListener?.('pagehide',()=>disarmQueue());
  function assertArmed(armId,url) {
    if(armId&&(queueArm?.id!==armId||queueArm.url!==url))
      throw Error('Queue is disabled');
  }
  async function send(text, expectedUrl, allowNewChat=false, queueArmId=null,flightId=null) {
    assertArmed(queueArmId,expectedUrl);
    if (location.href !== expectedUrl)
      throw Error('Conversation changed; wake cancelled');
    if (allowNewChat && !newChatPage())
      throw Error('New-chat bootstrap is only permitted on the new-chat page');
    if (!allowNewChat && !location.pathname.includes('/c/'))
      throw Error('Open an existing ChatGPT conversation before sending a wake');
    const deadlineReady = Date.now() + 8000;
    let readiness = state(allowNewChat);
    while (readiness.state === 'unknown' && Date.now() < deadlineReady) {
      await sleep(200);
      assertArmed(queueArmId,expectedUrl);
      if (location.href !== expectedUrl)
        throw Error('Conversation changed while waiting for the editor');
      readiness = state(allowNewChat);
    }
    if (readiness.state === 'exhausted') assertNotExhausted();
    if (readiness.state !== 'idle')
      throw Error('Chat not ready (' + readiness.state + '): ' + (readiness.reason || 'unknown reason'));
    const input = editor();
    assertArmed(queueArmId,expectedUrl);
    assertNotExhausted();
    setText(input, text);
    const deadline = Date.now() + 6000;
    while (Date.now() < deadline) {
      assertArmed(queueArmId,expectedUrl);
      if (location.href !== expectedUrl)
        throw Error('Conversation changed while sending');
      assertNotExhausted();
      if (isGenerating()) throw Error('Chat started generating before submit');
      if (hasComposerAttachments(input))
        throw Error('Attachment appeared before wake submit; prompt left in composer');
      const button = one(sendSelectors);
      if (button && !button.disabled && button.getAttribute('aria-disabled') !== 'true') {
        if(queueArmId){
          // Never submit text that the user changed during the asynchronous wait.
          const sameText=()=>((input.value??input.innerText??input.textContent??'')
            .replace(/\r\n/g,'\n').trim()===text.replace(/\r\n/g,'\n').trim());
          if(editor()!==input||!sameText())throw Error('Composer text changed');
          const permission=await chrome.runtime.sendMessage({
            type:'queue:authorize-submit',armId:queueArmId,flightId,
          });
          assertArmed(queueArmId,expectedUrl);
          if(!permission?.ok||!permission.allowed||location.href!==expectedUrl||
             isGenerating()||hasComposerAttachments(input)||editor()!==input||!sameText()||
             button!==one(sendSelectors)||button.disabled||button.getAttribute('aria-disabled')==='true')
            throw Error('Queue submission cancelled; prompt left in composer');
        }
        assertNotExhausted();
        try {button.click();}
        catch(error){error.clickAttempted=true;throw error;}
        return { submitted: true };
      }
      await sleep(100);
    }
    // Do not silently overwrite or clear a draft after a failed send.
    throw Error('ChatGPT send control is unavailable; prompt left in composer');
  }

  const seen = new Set();
  chrome.runtime.onMessage.addListener((message, _sender, respond) => {
    // Ignore messages for other content scripts. In particular, the HUD owns
    // "network:hud-show" and must be the only responder for it.
    if (!['agent:probe','agent:send','agent:queue-arm','agent:queue-disarm',
          'agent:queue-state'].includes(message?.type))return false;
    (async () => {
      if(message.type==='agent:queue-state')
        return {ok:true,armId:queueArm?.id||null,url:location.href};
      if(message.type==='agent:queue-disarm'){
        disarmQueue(message.armId);
        return {ok:true};
      }
      if(message.type==='agent:queue-arm'){
        if(typeof message.armId!=='string'||location.href!==message.url||
           !location.pathname.includes('/c/'))throw Error('Conversation changed');
        assertNotExhausted();
        disarmQueue();
        queueArm={id:message.armId,url:message.url};
        queueTimer=setInterval(()=>void queueTick(),1000);
        return {ok:true};
      }
      if (message?.type === 'agent:probe')
        return { ok: true, ...state() };
      if (message?.type === 'agent:send') {
        if (message.wakeId && seen.has(message.wakeId))
          return { ok: true, duplicate: true };
        if(sending)return {ok:false,notSubmitted:true,error:'Another submission is in progress'};
        sending=true;
        try {
          const result = await send(message.text,message.url,message.allowNewChat===true,
            message.queueArmId,message.flightId);
          if (message.wakeId) seen.add(message.wakeId);
          return { ok: true, ...result };
        } catch(error){
          return {ok:false,notSubmitted:!error.clickAttempted,error:String(error.message||error),code:error.code};
        } finally {sending=false;}
      }
      return { ok: false, error: 'Unknown operation' };
    })().then(respond).catch(e => respond({ ok: false, error: String(e.message || e) }));
    return true;
  });
})();
