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
  // Only message metadata, never read the text of a conversation.
  function chatCountSnapshot() {
    const url=location.href;
    const entries=[];
    const seenIds=new Set();
    const add=(id,role,turn=null)=>{
      if(!['user','assistant'].includes(role)||!id||seenIds.has(role+':'+id))return;
      entries.push({id,role,turn});
      seenIds.add(role+':'+id);
    };
    let source='legacy',atTail=true;
    if(location.pathname.includes('/c/') && document.readyState!=='loading') {
      // Current ChatGPT renders only a window of its transcript. The
      // accepted prompt and assistant response wrappers carry stable IDs.
      // H4 role labels, reasoning/tool cards and nested DIL components
      // are not additional messages.
      // ChatGPT replaced the rail transcript marker with a conversation
      // selection target. Both wrappers contain the same virtual turn list.
      // A selector union deduplicates turns if both markers are present.
      const virtualTurns=[...document.querySelectorAll(
        'main [data-rail-chat-transcript] [data-virtualized-turn], ' +
        'main [data-chatgpt-conversation-selection-target] [data-virtualized-turn]')];
      if(virtualTurns.length) {
        source='virtualized';
        const last=virtualTurns.at(-1);
        const windowNode=last.parentElement;
        const fullList=windowNode?.parentElement;
        // The virtual window is offset inside a full-height list. Do not
        // initialize a baseline while viewing historical scrollback.
        // Use actual list geometry, not scrollTop or a fixed viewport size.
        const windowRect=windowNode?.getBoundingClientRect();
        const fullRect=fullList?.getBoundingClientRect();
        atTail=!!(windowRect && fullRect && fullRect.height>0 &&
          Math.abs(fullRect.bottom-windowRect.bottom)<=8);
        for(const turnNode of virtualTurns) {
          for(const node of turnNode.querySelectorAll(
            '[data-accepted-prompt-id], [data-chatgpt-assistant-response][data-chatgpt-search-message-ids]')) {
            if(node.hasAttribute('data-accepted-prompt-id')) {
              add(node.getAttribute('data-accepted-prompt-id'),'user');
            } else {
              for(const id of (node.getAttribute('data-chatgpt-search-message-ids')||'').trim().split(/\s+/))
                add(id,'assistant');
            }
          }
        }
      } else {
        // Legacy ChatGPT layout.
        for(const node of document.querySelectorAll('main [data-message-author-role][data-message-id]')) {
          const role=node.getAttribute('data-message-author-role');
          const id=node.getAttribute('data-message-id');
          const turnNode=node.closest('[data-testid^="conversation-turn-"]');
          const match=turnNode?.getAttribute('data-testid')?.match(/^conversation-turn-(\d+)$/);
          add(id,role,match?Number(match[1]):null);
        }
      }
    }
    // An empty/loading transcript is not a valid baseline for an existing chat.
    return {url,ready:entries.length>0,entries,source,atTail};
  }

  // Observe metadata changes independently of the HUD and of PUSH activity.
  // Send only a notification; the worker requests a fresh snapshot, validates
  // the conversation, and serializes persistence with binding operations.
  if(typeof MutationObserver!=='undefined') {
    let countTimer=null,lastSignature=null,lastAttempt=null,notifying=false;
    const notify=async(retry=false)=>{
      if(notifying)return;
      const snap=chatCountSnapshot();
      if(!snap.ready || (snap.source==='virtualized' && !snap.atTail))return;
      const signature=JSON.stringify([snap.url,snap.source,snap.atTail,snap.entries]);
      if(signature===lastSignature || (!retry && signature===lastAttempt))return;
      lastAttempt=signature;
      notifying=true;
      try {
        const result=await chrome.runtime.sendMessage({type:'network:chat-count-changed',url:snap.url});
        // A successful RPC is not proof that a baseline or observation was
        // persisted. Retry unchanged metadata on the periodic fallback,
        // rather than on every unrelated DOM mutation.
        if(result?.ok && result.counted===true)lastSignature=signature;
      } catch {} finally {notifying=false;}
    };
    const observer=new MutationObserver(()=>{
      if(countTimer===null)countTimer=setTimeout(()=>{countTimer=null;void notify();},350);
    });
    observer.observe(document.documentElement,{subtree:true,childList:true,
      attributes:true,attributeFilter:['data-message-id','data-message-author-role','data-testid',
        'data-accepted-prompt-id','data-chatgpt-search-message-ids','data-chatgpt-assistant-response',
        'data-virtualized-turn','data-turn-key','data-rail-chat-transcript','data-chatgpt-conversation-selection-target']});
    // Periodic fallback for a temporarily suspended worker, or missed mutations.
    setInterval(()=>void notify(true),5000);
    void notify();
  }

  // Stronger positive evidence for recovery of a stale network observation.
  // A ready, enabled voice-mode launcher in the empty composer is distinct
  // from merely failing to find a (possibly renamed) stop-generation button.
  // Unknown layouts/locales keep the conservative network veto.
  function idleComposerReady(input) {
    if (sending || !input?.getClientRects?.().length || input.disabled || input.readOnly ||
        input.getAttribute?.('aria-disabled') === 'true' ||
        input.getAttribute?.('contenteditable') === 'false') return false;
    const form = input.closest('form[data-chatgpt-composer]') || input.closest('form');
    const selector = 'button[aria-label="Start voice mode"], ' +
      'button[aria-label="Start voice conversation"], button[aria-label="Start voice chat"], ' +
      'button[aria-label="Начать голосовой разговор"]';
    return !!form && [...form.querySelectorAll(selector)].some(button =>
      !button.disabled && button.getAttribute('aria-disabled') !== 'true' &&
      button.getClientRects().length > 0 &&
      (typeof getComputedStyle !== 'function' || getComputedStyle(button).visibility === 'visible'));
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
    return { state: 'idle', reason: 'composer ready, no generation', url: location.href,
      idleReady: idleComposerReady(input) };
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
    try { ok = document.execCommand(text ? 'insertText' : 'delete', false, text); } catch {}
    if (!ok) {
      input.textContent = text;
      input.dispatchEvent(new InputEvent('input', {
        bubbles: true, inputType: 'insertText', data: text,
      }));
    }
  }

  // Only a prompt inserted by this document's adapter can be retried.
  // Never adopt arbitrary drafts (including pasted wake-looking text).
  const WAKE_RETRY_MS=5*60_000, WAKE_MAX_CLICKS=3;
  let ownedWake=null;
  let composerActivityAt=0;
  const composerText=input=>(input?.value??input?.innerText??input?.textContent??'')
    .replace(/\r\n/g,'\n').trim();
  function ownsWake(wake) {
    return !!wake && ownedWake===wake && location.href===wake.url &&
      editor()===wake.input && composerText(wake.input)===wake.text &&
      !hasComposerAttachments(wake.input) && !conversationExhausted();
  }
  function visibleAlert() {
    return [...document.querySelectorAll('[role="alert"]')].some(el=>{
      const rect=el.getBoundingClientRect?.();
      return !!el.textContent?.trim() && el.getClientRects().length>0 &&
        (!rect || (rect.width>1 && rect.height>1)) &&
        (typeof getComputedStyle!=='function'||getComputedStyle(el).visibility==='visible');
    });
  }
  // Any real user edit revokes ownership permanently, even if the old
  // text is later restored. Programmatic insertion occurs before arming.
  document.addEventListener?.('beforeinput',event=>{
    if(event.isTrusted && (event.target===editor()||editor()?.contains?.(event.target))) {
      composerActivityAt=Date.now();
      if(ownedWake)abandonWake();
    }
  },true);
  document.addEventListener?.('input',event=>{
    if(event.isTrusted && (event.target===editor()||editor()?.contains?.(event.target))) {
      composerActivityAt=Date.now();
      if(ownedWake)abandonWake();
    }
  },true);
  // A real user submission revokes automatic ownership even if the
  // composer text has not changed yet.
  document.addEventListener?.('click',event=>{
    if(!event.isTrusted || !ownedWake)return;
    const form=ownedWake.input.closest('form');
    const button=event.target?.closest?.('button');
    if(button && form?.contains(button)) {
      if(sendSelectors.some(selector=>button.matches(selector)))abandonWake();
    }
  },true);
  document.addEventListener?.('keydown',event=>{
    if(event.isTrusted && event.key==='Enter' && ownedWake &&
       (event.target===ownedWake.input || ownedWake.input.contains?.(event.target)))
      abandonWake();
  },true);
  function abandonWake() {ownedWake=null;}
  // Only discard the exact, still-owned draft from its original editor.
  // For a regular wake with attempted clicks, the worker must additionally
  // authorize cleanup from its unchanged request history and the content
  // script must have observed a settled, unconfirmed click. Ambiguous
  // exceptions, accepted prompts, user edits, navigation and uploads are
  // never cleared. Local TODO reminders retain their never-clicked rule.
  function cancelOwnedWake(wake, discardTodo=true, discardWake=false, discardUnconfirmed=false) {
    if(ownedWake!==wake)return false;
    const input=editor();
    const allowed=wake.todoReminder ? discardTodo && wake.clicks===0 :
      discardWake && (wake.clicks===0 || (discardUnconfirmed && wake.clickSettled && !visibleAlert()));
    const discard=allowed && input===wake.input && ownsWake(wake) && !isGenerating();
    abandonWake();
    if(discard) {
      try {setText(input,'');return !composerText(input);} catch {/* fail closed */}
    }
    return false;
  }
  function acceptedWake(wake) {
    if(ownedWake===wake)ownedWake=null;
    seen.add(wake.id);
    return {ok:true,submitted:true};
  }
  function pendingResult(wake) {
    return {ok:false,retryableWake:true,notSubmitted:wake.clicks===0,
      unconfirmedClick:wake.clickSettled===true,
      error:'Wake remains in composer; waiting for send control'};
  }
  function stoppedWake(wake) {
    const result={ok:false,notSubmitted:wake.clicks===0,
      unconfirmedClick:wake.clickSettled===true,error:'Wake retry stopped'};
    // A normal wake must remain owned until the worker decides whether
    // there is enough evidence to discard it. Do not orphan its text.
    if(wake.todoReminder)cancelOwnedWake(wake);
    return result;
  }
  function wakeSendControl(input) {
    const form=input.closest('form[data-chatgpt-composer]') || input.closest('form');
    if(!form)return null;
    for(const selector of sendSelectors) {
      const scoped=selector==='form button[type="submit"]' ? 'button[type="submit"]' : selector;
      for(const button of form.querySelectorAll(scoped)) {
        if(!button.disabled && button.getAttribute('aria-disabled')!=='true' &&
           (!button.getClientRects || button.getClientRects().length>0) &&
           (typeof getComputedStyle!=='function' || getComputedStyle(button).visibility==='visible'))
          return button;
      }
    }
    return null;
  }
  async function submitOwnedWake(wake,waitMs) {
    const deadline=Date.now()+waitMs;
    do {
      assertNotExhausted();
      if(!ownsWake(wake)) {
        abandonWake();
        return {ok:false,notSubmitted:wake.clicks===0,error:'Wake draft changed or was removed'};
      }
      // Busy after a click is positive acceptance evidence. Busy before
      // the first click is not; wait without touching the draft.
      if(isGenerating() && wake.clicks>0)return acceptedWake(wake);
      if(Date.now()-wake.createdAt>=WAKE_RETRY_MS || wake.clicks>=WAKE_MAX_CLICKS)
        return stoppedWake(wake);
      // An alert before submission may disappear by the next heartbeat.
      // Never click through it; keep the bounded recovery attempt alive.
      if(visibleAlert())return pendingResult(wake);
      const button=wakeSendControl(wake.input);
      if(!isGenerating() && button) {
        const permission=await chrome.runtime.sendMessage({
          type:'network:authorize-wake-submit',wakeId:wake.id,url:wake.url,
        });
        assertNotExhausted();
        if(!ownsWake(wake)) {
          abandonWake();
          return {ok:false,notSubmitted:wake.clicks===0,error:'Wake draft changed'};
        }
        if(!permission?.ok||!permission.allowed) {
          const denied=permission?.ok===true && permission.allowed===false;
          if(wake.todoReminder)cancelOwnedWake(wake,denied && permission.discardTodo!==false);
          else if(denied && permission.discardWake===true && wake.clicks===0)
            cancelOwnedWake(wake,false,true);
          return {ok:false,notSubmitted:wake.clicks===0,error:'Wake submission no longer authorized'};
        }
        if(Date.now()-wake.createdAt>=WAKE_RETRY_MS)return stoppedWake(wake);
        if(!isGenerating() && !visibleAlert() && button===wakeSendControl(wake.input)) {
          wake.clickSettled=false;
          wake.clicks++;
          // A thrown click has ambiguous side effects. Do not replay it.
          try {button.click();}
          catch(error){abandonWake();error.clickAttempted=true;throw error;}
          // A click alone is not proof of acceptance. The background also
          // checks exact completion POSTs, including error responses.
          await sleep(800);
          if(location.href!==wake.url || ownedWake!==wake) {
            abandonWake();
            return {ok:false,notSubmitted:false,error:'Wake document or draft changed'};
          }
          if(isGenerating() || (editor() && !composerText(editor())))return acceptedWake(wake);
          if(!ownsWake(wake) || visibleAlert()) {
            abandonWake();
            return {ok:false,notSubmitted:false,error:'Wake changed or rejected'};
          }
          wake.clickSettled=true;
          return pendingResult(wake);
        }
      }
      if(Date.now()>=deadline)break;
      await sleep(100);
    } while(Date.now()<deadline);
    return pendingResult(wake);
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
  globalThis.addEventListener?.('pagehide',()=>{disarmQueue();abandonWake();});
  function assertArmed(armId,url) {
    if(armId&&(queueArm?.id!==armId||queueArm.url!==url))
      throw Error('Queue is disabled');
  }
  async function send(text, expectedUrl, allowNewChat=false, queueArmId=null,flightId=null,retryWakeId=null,expectedComposerActivityAt=null,todoReminder=false) {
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
    if(expectedComposerActivityAt!==null && expectedComposerActivityAt!==composerActivityAt)
      throw Error('Composer activity changed before TODO reminder');
    // Any new submission invalidates the previous draft ownership.
    abandonWake();
    setText(input, text);
    if(retryWakeId && !queueArmId && !allowNewChat) {
      // Chromium/contenteditable may render blank lines or whitespace
      // differently after insertText. Validate the insertion once, then
      // retain its actual rendered representation for strict retry checks.
      const renderedInput=editor();
      const rendered=composerText(renderedInput);
      const words=value=>value.replace(/\s+/g,' ').trim();
      if(!rendered || words(rendered)!==words(text))
        throw Error('Wake prompt insertion could not be verified');
      ownedWake={id:retryWakeId,url:expectedUrl,text:rendered,input:renderedInput,
        todoReminder:todoReminder===true,createdAt:Date.now(),clicks:0,clickSettled:false};
      return submitOwnedWake(ownedWake,6000);
    }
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
          'agent:queue-state','agent:chat-count-snapshot','agent:retry-wake','agent:forget-wake'].includes(message?.type))return false;
    (async () => {
      if(message.type==='agent:chat-count-snapshot')
        return {ok:true,...chatCountSnapshot()};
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
      if(message.type==='agent:forget-wake'){
        const discarded=ownedWake?.id===message.wakeId &&
          cancelOwnedWake(ownedWake,message.discardTodo!==false,
            message.discardWake===true,message.discardUnconfirmed===true);
        return {ok:true,discarded};
      }
      if(message.type==='agent:retry-wake'){
        if(sending)return {ok:false,retryableWake:true,error:'Another submission in progress'};
        const wake=ownedWake;
        if(!wake || wake.id!==message.wakeId || wake.url!==message.url)
          return {ok:false,error:'No matching owned wake draft'};
        if(!ownsWake(wake)){
          abandonWake();
          return {ok:false,error:'Owned wake draft changed'};
        }
        sending=true;
        try{return await submitOwnedWake(wake,0);}
        catch(error){abandonWake();return {ok:false,notSubmitted:!error.clickAttempted,
          code:error.code,error:String(error.message||error)};}
        finally{sending=false;}
      }
      if (message?.type === 'agent:probe') {
        // A worker can disappear without sending forget-wake. Only an
        // untouched, never-clicked owned draft is safe to expire locally.
        if(ownedWake && ownedWake.clicks===0 && Date.now()-ownedWake.createdAt>=WAKE_RETRY_MS)
          cancelOwnedWake(ownedWake,true,true);
        return { ok: true, ...state(), composerActivityAt };
      }
      if (message?.type === 'agent:send') {
        if (message.wakeId && seen.has(message.wakeId))
          return { ok: true, duplicate: true };
        if(sending)return {ok:false,notSubmitted:true,error:'Another submission is in progress'};
        sending=true;
        try {
          const result = await send(message.text,message.url,message.allowNewChat===true,
            message.queueArmId,message.flightId,message.retryWake===true?message.wakeId:null,
            message.expectedComposerActivityAt??null,message.todoReminder===true);
          if (message.wakeId && result.submitted) seen.add(message.wakeId);
          return { ok: true, ...result };
        } catch(error){
          abandonWake();
          return {ok:false,notSubmitted:!error.clickAttempted,error:String(error.message||error),code:error.code};
        } finally {sending=false;}
      }
      return { ok: false, error: 'Unknown operation' };
    })().then(respond).catch(e => respond({ ok: false, error: String(e.message || e) }));
    return true;
  });
})();
