import test from 'node:test';
import assert from 'node:assert/strict';
import {Client,ApiError,safeMessage} from './api.mjs';
import {createAssistantView} from './assistant.mjs';

function waveBytes(){
  const bytes=new Uint8Array(48);bytes.set(new TextEncoder().encode('RIFF'),0);bytes.set(new TextEncoder().encode('WAVE'),8);return bytes;
}
function binary({body=waveBytes(),headers={},status=200}={}){
  return new Response(body,{status,headers:{'Content-Type':'audio/wav','X-Synthetic-Audio':'true',...headers}});
}
function clientFixture(t,handler){
  const old=globalThis.fetch,calls=[];globalThis.fetch=async(...args)=>{calls.push(args);return handler?handler(...args):binary();};
  const client=new Client();client.csrf='synthetic-csrf-token';
  t.after(()=>{client.dispose();globalThis.fetch=old;});return {client,calls};
}

test('speech client sends server answer ID only with owner CSRF and no-store controls',async t=>{
  const f=clientFixture(t);const blob=await f.client.synthesize('42');assert.equal(blob.type,'audio/wav');assert.equal(blob.size,48);
  const [url,options]=f.calls[0];assert.equal(url,'/api/v1/speech');assert.equal(options.method,'POST');
  assert.deepEqual(JSON.parse(options.body),{answer_id:'42'});assert.equal(options.headers['X-CSRF-Token'],'synthetic-csrf-token');
  assert.equal(options.credentials,'same-origin');assert.equal(options.cache,'no-store');assert.equal(options.redirect,'error');assert.equal(options.referrerPolicy,'no-referrer');assert.equal(f.client.inFlight.size,0);
});

test('speech client rejects malformed identities before fetch',async t=>{
  const f=clientFixture(t);for(const value of [1,'0','01','-1','../x','9007199254740992',''])await assert.rejects(()=>f.client.synthesize(value),error=>error instanceof ApiError&&error.code==='invalid_request');assert.equal(f.calls.length,0);
});

test('speech errors retain a fixed code but never expose provider body and do not retry',async t=>{
  const f=clientFixture(t,()=>new Response(JSON.stringify({error:{code:'speech_window_limit',message:'private provider response'}}),{status:429,headers:{'Content-Type':'application/json'}}));
  await assert.rejects(()=>f.client.synthesize('42'),error=>error.code==='speech_window_limit'&&error.status===429&&!error.message.includes('private provider'));
  assert.equal(f.calls.length,1);assert.equal(f.client.inFlight.size,0);
});

test('invalid response headers abort the unused stream',async t=>{
  const f=clientFixture(t,()=>binary({headers:{'Content-Type':'application/json'}}));
  await assert.rejects(()=>f.client.synthesize('42'),error=>error.code==='invalid_response');
  assert.equal(f.calls[0][1].signal.aborted,true);assert.equal(f.client.inFlight.size,0);
});

test('stream byte cap cancels excessive binary audio without trusting Content-Length',async t=>{
  let cancelled=false;const stream=new ReadableStream({start(controller){controller.enqueue(new Uint8Array(5760045));},cancel(){cancelled=true;}});
  const f=clientFixture(t,()=>binary({body:stream}));await assert.rejects(()=>f.client.synthesize('42'),error=>error.code==='invalid_response');assert.equal(cancelled,true);assert.equal(f.calls.length,1);
});

test('an explicit abort on a completed fetch boundary cannot return private audio',async t=>{
  const abort=new AbortController();const f=clientFixture(t,()=>{abort.abort();return binary();});
  await assert.rejects(()=>f.client.synthesize('42',abort.signal),error=>error.name==='AbortError');assert.equal(f.calls.length,1);
});

test('client logout disposal aborts outstanding synthesis and erases CSRF',async t=>{
  let started;const entered=new Promise(done=>{started=done;});
  const f=clientFixture(t,(_url,options)=>new Promise((_resolve,reject)=>{started();options.signal.addEventListener('abort',()=>reject(new DOMException('Aborted','AbortError')),{once:true});}));
  const pending=f.client.synthesize('42');await entered;f.client.dispose();await assert.rejects(()=>pending,error=>error.code==='speech_uncertain');assert.equal(f.client.csrf,'');assert.equal(f.client.inFlight.size,0);assert.equal(f.calls.length,1);
});

function assistantFixture(){
  class Element{
    constructor(tag,attrs={}){this.tag=tag;this.attrs=attrs;this.children=[];this.listeners={};this.value=attrs.value||'';}
    append(...nodes){this.children.push(...nodes.flat(Infinity).filter(x=>x!==undefined&&x!==null&&x!==false));}
    replaceChildren(...nodes){this.children=[];this.append(...nodes);}
    addEventListener(name,fn){this.listeners[name]=fn;}
    get textContent(){return this.children.map(x=>x.textContent??String(x)).join(' ');}
    set textContent(text){this.children=[String(text)];}
  }
  const root=new Element('main'),players=[];
  const el=(tag,attrs={},...children)=>{const node=new Element(tag,attrs);node.append(...children);return node;};
  const ui={root,el,button:(label,click,kind,attrs={})=>el('button',{...attrs,click,kind},label),
    linkButton:(label,route)=>el('a',{route},label),intro:(...text)=>el('header',{},text),notice:text=>el('aside',{},text),field:(name,node)=>el('label',{},name,node),
    replace:(node,...children)=>node.replaceChildren(...children),notify:()=>{},safeMessage,markDirty:()=>{},isCurrent:()=>true,
    send:async()=>{},read:async()=>{},clear:async()=>{},
    speech:id=>{const player={id,node:el('section'),disposed:false,dispose(){this.disposed=true;}};players.push(player);return player;}};
  const view=createAssistantView(ui);return {view,players,root};
}
const snapshot=(messages)=>({available:true,busy:false,revision:2,messages,context_pairs_used:0,context_pairs_total:0});
const pair=(id='1')=>[{role:'user',text:'Question',speech_id:'CLIENT_UNTRUSTED'},{role:'assistant',text:'Answer',speech_id:id}];

test('assistant attaches speech only to saved assistant IDs and disposes old player on refreshed history',()=>{
  const f=assistantFixture();f.view.renderAssistant(snapshot(pair()));assert.deepEqual(f.players.map(x=>x.id),['1']);
  f.view.renderAssistant(snapshot(pair('3')));assert.equal(f.players[0].disposed,true);assert.deepEqual(f.players.map(x=>x.id),['1','3']);
  f.view.dispose();assert.equal(f.players[1].disposed,true);
});

test('assistant empty history and invalid rerender release existing private playback',()=>{
  const f=assistantFixture();f.view.renderAssistant(snapshot(pair()));f.view.renderAssistant(snapshot([]));assert.equal(f.players[0].disposed,true);
  f.view.renderAssistant(snapshot(pair('3')));f.view.renderAssistant({available:false});assert.equal(f.players[1].disposed,true);
});
