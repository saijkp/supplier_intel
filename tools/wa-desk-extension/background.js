chrome.runtime.onMessage.addListener((msg,sender,reply)=>{
  if(sender.tab?.url?.startsWith('https://web.whatsapp.com/') && msg.type==='api'){
    (async()=>{const cfg=await chrome.storage.local.get(['base','token']);const base=new URL(cfg.base);if(base.protocol!=='https:'&&base.hostname!=='localhost')throw Error('HTTPS required');if(!/^\/deal-closer\/(kick|whatsapp\/ingest|desk\/(heartbeat|chats|outbox(?:\/\d+\/result)?))$/.test(msg.path))throw Error('Invalid path');const response=await fetch(base.origin+msg.path,{method:msg.body?'POST':'GET',headers:{Authorization:'Bearer '+cfg.token,'Content-Type':'application/json'},body:msg.body?JSON.stringify(msg.body):undefined});if(!response.ok)throw Error('API refused');return response.json();})().then(data=>reply({data})).catch(()=>reply({error:'Desk API unavailable'}));return true;
  }
});
