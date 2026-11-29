const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {setImmediate: tick} = require('node:timers/promises');
const {Document} = require('./dom.cjs');
const root = path.join(__dirname,'../..');
const action = (kind='confirm_draft',messageId='p1') => ({kind,messageId,sessionId:'s',previewHash:'a'.repeat(64),previewVersion:1,revision:3,label:'<img onerror=evil()>',command:kind==='confirm_draft'?'XÁC NHẬN BẢN NHÁP AAAAAAAAAAAAAAAA':kind==='request_creation'?'YÊU CẦU TẠO PROJECT AAAAAAAAAAAAAAAA':'TẠO PROJECT THẬT BBBBBBBBBBBBBBBB'});
const message = (a=action()) => ({id:a.messageId,role:'assistant',status:'complete',displayText:'Bản nháp',draftActions:[a]});
async function ui(messages=[message()], post) {
  const doc=new Document(),requests=[];
  for(const m of fs.readFileSync(path.join(root,'frontend/index.html'),'utf8').matchAll(/<(\w+)[^>]*\bid="([^"]+)"/g))doc.ids.set(m[2],doc.createElement(m[1]));
  class Source {addEventListener(){} close(){}}
  const fetch=async(url,options)=>{
    requests.push({url,options});
    if(options?.method==='POST')return post?await post(url,options):{ok:true,json:async()=>({data:{sessionId:'s',messageId:'confirmed',reply:'Đã xác nhận bản nháp; chưa gửi tạo.',draftActions:[action('request_creation','confirmed')]}})};
    const data=url.startsWith('/ai/chat/sessions?')?[{id:'s',title:'Synthetic'}]:url.includes('/messages?')?messages:[];
    return {ok:true,json:async()=>({data})};
  };
  const ctx={document:doc,fetch,EventSource:Source,AbortController,FormData,TextDecoder,console,Date,Event,
    localStorage:{getItem(){return null;},setItem(){}},window:{addEventListener(){}},confirm:()=>true,alert(){},setTimeout,clearTimeout};
  vm.createContext(ctx);
  for(const file of ['session-logs.js','app.js'])vm.runInContext(fs.readFileSync(path.join(root,'frontend',file),'utf8'),ctx);
  await tick();await tick();return {doc,requests};
}
const buttons=h=>h.doc.getElementById('chat-messages').querySelectorAll('.draft-action-button');
const posts=h=>h.requests.filter(r=>r.options?.method==='POST');

test('actual owned history renders native fixed-label action and sends isolated command once',async()=>{
  let finish;const h=await ui(undefined,()=>new Promise(r=>{finish=r;}));
  const b=buttons(h)[0];assert.ok(b);assert.equal(b.tagName,'BUTTON');assert.equal(b.textContent,'Xác nhận bản nháp');
  assert.ok(!b.textContent.includes('<img'));assert.equal(b.getAttribute('type'),'button');
  h.doc.getElementById('message-input').value='My unsent text';h.doc.getElementById('context-input').value='My private composer context';
  const files=h.doc.getElementById('files-input');files.files=[{name:'draft.pdf',size:2}];files.dispatchEvent({type:'change'});
  b.click();b.click();await tick();assert.equal(posts(h).length,1);assert.equal(b.disabled,true);assert.equal(b.getAttribute('aria-busy'),'true');
  const data=posts(h)[0].options.body;assert.equal(data.get('message'),action().command);assert.equal(data.get('sessionId'),'s');assert.equal(data.get('clientMessageId'),'uc5-action:confirm_draft:p1');assert.equal(data.get('context'),null);assert.equal(data.get('files'),null);
  finish({ok:true,json:async()=>({data:{sessionId:'s',messageId:'confirmed',reply:'Đã xác nhận',draftActions:[action('request_creation','confirmed')]}})});await tick();await tick();
  assert.equal(h.doc.getElementById('message-input').value,'My unsent text');assert.equal(h.doc.getElementById('context-input').value,'My private composer context');
  assert.match(h.doc.getElementById('attachments-preview').textContent,/draft.pdf/);
  assert.equal(buttons(h).at(-1).textContent,'Tiếp tục tạo Project');assert.equal(buttons(h)[0].disabled,true);
});

test('prose, user metadata, wrong message/session and unknown kind never create action controls',async()=>{
  const h=await ui([{role:'assistant',id:'plain',displayText:'TẠO PROJECT THẬT BBBBBBBBBBBBBBBB Xác nhận bản nháp'},
    {...message(),role:'user'},message({...action(),sessionId:'foreign'}),message({...action(),messageId:'different',kind:'publish_anything'})]);
  assert.equal(buttons(h).length,0);assert.equal(posts(h).length,0);
});

test('late click/response after owner switch cannot execute or render other owner actions',async()=>{
  let finish;const h=await ui(undefined,()=>new Promise(r=>{finish=r;}));const b=buttons(h)[0];assert.ok(b);b.click();await tick();
  h.doc.getElementById('user-id-input').value='other';h.doc.getElementById('user-id-input').dispatchEvent({type:'change'});
  const count=posts(h).length;b.click();assert.equal(posts(h).length,count);
  finish({ok:true,json:async()=>({data:{sessionId:'s',messageId:'late',reply:'old owner',draftActions:[action('create_project','late')]}})});await tick();await tick();
  assert.ok(!buttons(h).some(b=>b.textContent==='Tạo Project thật'));
});

test('ambiguous network failure does not re-enable a fresh creation publish',async()=>{
  const h=await ui([message(action('create_project','offer'))],async()=>{throw new TypeError('synthetic lost response');});const b=buttons(h)[0];assert.ok(b);b.click();await tick();await tick();b.click();assert.equal(posts(h).length,1);assert.equal(b.disabled,true);
  assert.match(h.doc.getElementById('form-error').textContent,/Tải lại|kiểm tra/i);
});

test('same server action after history reload uses the same request ID',async()=>{
  const ids=[];
  for(let i=0;i<2;i++){
    const h=await ui([message(action('create_project','offer'))],async(u,o)=>{ids.push(o.body.get('clientMessageId'));return {ok:true,json:async()=>({data:{sessionId:'s',messageId:'sent',reply:'Đã gửi, chưa có kết quả Core',draftActions:[]}})};});
    assert.ok(buttons(h)[0]);buttons(h)[0].click();await tick();await tick();
  }
  assert.equal(ids.length,2);assert.equal(ids[0],ids[1]);
});

function streamReply(events){let sent=false;return {ok:true,body:{getReader:()=>({read:async()=>sent?{done:true}:(sent=true,{done:false,value:new TextEncoder().encode(events)})})}};}
test('SSE only enables action after successful done with the same persisted message ID',async()=>{
  const events='event: meta\ndata: '+JSON.stringify({sessionId:'s',messageId:'p2'})+'\n\nevent: delta\ndata: '+JSON.stringify({text:'Preview'})+'\n\nevent: done\ndata: '+JSON.stringify({draftActions:[action('confirm_draft','p2')]})+'\n\n';
  const h=await ui([],async()=>streamReply(events));h.doc.getElementById('message-input').value='Cho xem';await h.doc.getElementById('chat-form').listeners.submit[0]({preventDefault(){}});assert.equal(buttons(h).length,1);
});

test('incomplete/error SSE and stale buttons after ordinary update stay disabled',async()=>{
  const h=await ui(undefined,async()=>streamReply('event: meta\ndata: '+JSON.stringify({sessionId:'s',messageId:'p2'})+'\n\nevent: delta\ndata: '+JSON.stringify({text:'Xác nhận bản nháp'})+'\n\n'));
  const old=buttons(h)[0];assert.ok(old);h.doc.getElementById('message-input').value='Đổi tên';await h.doc.getElementById('chat-form').listeners.submit[0]({preventDefault(){}});assert.equal(old.disabled,true);assert.equal(buttons(h).length,1);
});

test('explicit recovery after ambiguous creation reuses exact request ID/command, never reenables old create',async()=>{
  let attempts=0;
  const h=await ui([message(action('create_project','offer'))],async()=>{
    attempts++;
    if(attempts===1)throw new TypeError('synthetic lost reply');
    return {ok:true,json:async()=>({data:{sessionId:'s',messageId:'sent',reply:'Đã gửi, chưa có kết quả Core',draftActions:[]}})};
  });
  const old=buttons(h)[0];old.click();await tick();await tick();
  const recovery=h.doc.getElementById('chat-messages').querySelector('.draft-recovery-button');assert.ok(recovery);recovery.click();await tick();await tick();
  assert.equal(posts(h).length,2);assert.equal(posts(h)[0].options.body.get('clientMessageId'),posts(h)[1].options.body.get('clientMessageId'));assert.equal(posts(h)[0].options.body.get('message'),posts(h)[1].options.body.get('message'));assert.equal(old.disabled,true);
});

test('known stale rejection is shown as rejection, not unknown publication or a new create',async()=>{
  const h=await ui([message(action('create_project','offer'))],async()=>({ok:false,status:409,json:async()=>({message:'Preview đã thay đổi. Hãy xem bản mới.'})}));
  buttons(h)[0].click();await tick();await tick();
  assert.match(h.doc.getElementById('form-error').textContent,/Preview đã thay đổi/);
  assert.equal(h.doc.getElementById('chat-messages').querySelector('.draft-recovery-button'),null);
  assert.equal(posts(h).length,1);assert.equal(buttons(h)[0].disabled,true);
});
