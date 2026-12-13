/* One browser-wide theme for extension surfaces. Content scripts must use
   the narrow worker API, never access the trusted credential storage. */
(() => {
  const KEY = 'workspaceTheme';
  const valid = value => ['dark','light','system'].includes(value);
  const normalize = value => valid(value) ? value : 'dark';

  function bind({root, control, read, write, subscribe, onError=()=>{}}) {
    let generation=0;
    let writes=Promise.resolve();
    function apply(value) {
      const theme=normalize(value);
      root.dataset.theme=theme;
      if(control)control.value=theme;
    }
    async function refresh() {
      const version=++generation;
      try {
        // Wait for writes from this surface; ignore stale read responses.
        await writes;
        const theme=await read();
        if(version===generation)apply(theme);
      } catch(error) {
        if(version===generation)onError(error);
      }
    }
    if(control)control.addEventListener('change',()=>{
      const theme=normalize(control.value);
      ++generation;apply(theme);
      const operation=writes.then(()=>write(theme));
      writes=operation.catch(error=>{onError(error);});
      void operation.then(refresh,refresh);
    });
    subscribe(()=>void refresh());
    return {refresh};
  }

  function page(chrome,root,control,onError) {
    return bind({
      root,control,onError,
      read:async()=> (await chrome.storage.local.get(KEY))[KEY],
      write:theme=>chrome.storage.local.set({[KEY]:theme}),
      subscribe:notify=>chrome.storage.onChanged?.addListener((changes,area)=>{
        if(area==='local'&&Object.hasOwn(changes,KEY))notify();
      }),
    });
  }
  const api={KEY,valid,normalize,bind,page};
  globalThis.AgentNetworkTheme=api;
  if(typeof module!=='undefined')module.exports=api;
})();
