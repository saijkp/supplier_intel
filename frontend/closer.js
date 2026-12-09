/* Approval text is rendered as text, never trusted HTML. IDs are stable card numbers. */
async function closerPost(path, body) {
  return dailyPost(path, body);
}
async function loadCloserApprovals() {
  try {
    const rows = await api('/deal-closer/approvals');
    const root = $('closerCards'); root.replaceChildren();
    for (const row of rows) {
      const card=document.createElement('article');card.className='panel';
      const title=document.createElement('h2');title.textContent='#'+row.id+' | Deal '+row.deal_id+' | '+row.category+' | '+row.state;
      const recipient=document.createElement('p');recipient.textContent=row.channel+' to '+row.payload.to;
      const reason=document.createElement('p');reason.textContent=[row.payload.reason,...row.guardrail_result.blocked,...row.guardrail_result.approval,...row.guardrail_result.defer].join('; ');
      const input=document.createElement('textarea');input.className='input';input.rows=7;input.value=row.payload.text;input.setAttribute('aria-label','Message for approval '+row.id);
      card.append(title,recipient,reason,input);
      if(['queued','approved'].includes(row.state)) for (const [decision,label] of [['approve','Approve'],['edit','Save edit'],['reject','Reject']]) {
        const b=document.createElement('button');b.className='btn';b.textContent=label;
        b.onclick=async()=>{try{await closerPost('/deal-closer/approvals/'+row.id,{decision,text:input.value});await loadCloserApprovals();}catch(e){$('closerNotice').textContent='Action refused. Check recipient, privacy rules and card state.';}};
        card.append(b);
      }
      root.append(card);
    }
    $('closerNotice').textContent=rows.length?'Approval releases WhatsApp to the human reply desk; email uses its send switch.':'No approvals waiting.';
  }catch(e){$('closerNotice').textContent='Could not load approvals. Refresh to retry.';}
}
async function loadCloserToday() {
  try {
    const data=await api('/deal-closer/today');const root=$('closerToday');root.replaceChildren();
    const h=document.createElement('h2');h.textContent='Daily close list';root.append(h);
    for(const [key,label] of [['urgent','URGENT: they wrote last'],['calls','Calls today'],['closest_to_deposit','Closest to deposit']]) {
      const p=document.createElement('p');p.textContent=label+': '+(data[key].map(x=>x.ledger.reference+' — '+(x.ledger.blocker_note||x.playbook.goal)).join('; ')||'None');root.append(p);
    }
    const p=document.createElement('p');p.textContent='Owner cards: '+data.owner.length+' | Desk: '+(data.desk_health.desk_down?'DOWN: no ingest for two working hours':'healthy')+' | WA gaps: '+data.gaps.length+' | Supplier quotes overdue: '+data.supplier_quotes_overdue.length+' | Yesterday: '+JSON.stringify(data.yesterday);root.append(p);
  }catch(e){$('closerToday').textContent='Daily close list unavailable. Refresh to retry.';}
}
$('closerRefresh').onclick=loadCloserApprovals;
$('closerRoutine').onclick=async()=>{try{await closerPost('/deal-closer/approvals/routine',{});await loadCloserApprovals();}catch(e){$('closerNotice').textContent='Could not approve routine cards.';}};
let closerAlertSeen = new Set();
let closerAlertsLoaded = false;
async function pollCloserAlerts() {
  try {
    const rows = await api('/deal-closer/alerts');
    const root = $('closerAlerts'); if (!root) return;
    root.replaceChildren();
    for (const row of rows.slice(-20).reverse()) {
      const p=document.createElement('p');p.textContent=row.content;root.append(p);
      if (closerAlertsLoaded && !closerAlertSeen.has(row.id) && 'Notification' in window && Notification.permission==='granted') new Notification('IK closer', {body:row.content});
      closerAlertSeen.add(row.id);
    }
    closerAlertsLoaded=true;
  } catch (_) { /* Preserve existing alerts during network loss. */ }
}
setInterval(pollCloserAlerts, 60000);
pollCloserAlerts();
