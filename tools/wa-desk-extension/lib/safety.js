(function(root){
const digits=v=>String(v||'').replace(/\D/g,'');
function quiet(now){const p=new Intl.DateTimeFormat('en-GB',{timeZone:'Europe/London',weekday:'short',hour:'2-digit',hourCycle:'h23'}).formatToParts(now);const val=k=>p.find(x=>x.type===k).value;return val('weekday')==='Sun'||+val('hour')<8||+val('hour')>=20;}
const day=t=>new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/London',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(t));
function allowed(attempts,now){return !quiet(now)&&attempts.filter(t=>now-t<3600000).length<15&&attempts.filter(t=>day(t)===day(now)).length<40;}
function valid(item,now){const ago=now-new Date(item.last_inbound_at);return digits(item.phone_e164).length>=8&&item.text?.length>0&&ago>=0&&ago<=30*86400000;}
function parse(row){if(!['in','out'].includes(row.direction)||!row.ts||!Number.isFinite(Date.parse(row.ts)))throw Error('Unrecognised message');return {direction:row.direction,ts:new Date(row.ts).toISOString(),text:String(row.text||''),attachment_names:row.attachment_names||[]};}
function fromPre(pre,own,text,attachments){const m=String(pre||'').match(/\[(\d{1,2}):(\d{2})\s*(am|pm)?,\s*(\d{1,2})\/(\d{1,2})\/(\d{4})\]\s*([^:]*):/i);if(!m)throw Error('Unknown timestamp format');let h=+m[1]%12;if(!m[3])h=+m[1];else if(m[3].toLowerCase()==='pm')h+=12;return {direction:m[7].trim()===own?'out':'in',ts:new Date(+m[6],+m[5]-1,+m[4],h,+m[2]).toISOString(),text:String(text||''),attachment_names:attachments||[]};}
const api={digits,quiet,allowed,valid,parse,fromPre};if(typeof module!=='undefined')module.exports=api;else root.WASafety=api;
})(globalThis);
