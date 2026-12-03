import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {runInNewContext} from 'node:vm';
import {createAssistantView,assistantChatReady,assistantContextCopy} from './assistant.mjs';
import {ApiError,safeMessage,normalizedRoute} from './api.mjs';
import {DemoClient} from './demo.mjs';

const pair=(text='Тестовый вопрос',answer='Тестовый ответ')=>[{role:'user',text},{role:'assistant',text:answer}];
const snapshot=(patch={})=>({available:true,revision:3,messages:[],busy:false,context_pairs_used:0,context_pairs_total:0,history_limit_pairs:20,...patch});
function fixture(overrides={}){
  class Element{
    constructor(tag,attrs={}){this.tag=tag;this.attrs=attrs;this.children=[];this.listeners={};this.value=attrs.value||'';this.disabled=!!attrs.disabled;this.hidden=false;}
    append(...nodes){this.children.push(...nodes.flat(Infinity).filter(n=>n!==false&&n!==null&&n!==undefined));}
    replaceChildren(...nodes){this.children=[];this.append(...nodes);}
    addEventListener(type,fn){this.listeners[type]=fn;}
    get textContent(){return this.children.map(n=>n.textContent??String(n)).join(' ');}
    set textContent(value){this.children=[String(value)];}
    focus(){this.focused=true;}
  }
  const root=new Element('main'),calls=[],notes=[],dirty=[];let active=true,reads=0;
  const el=(tag,attrs={},...children)=>{const node=new Element(tag,attrs);node.append(...children);if(tag==='select')node.value=(node.children.find(n=>n.attrs.selected)||node.children[0])?.attrs?.value||'';return node;};
  const ui={root,el,button:(name,click,kind,attrs={})=>el('button',{...attrs,click,kind},name),intro:(...text)=>el('header',{},text),notice:(text,kind)=>el('aside',{kind},text),field:(name,node)=>el('label',{},name,node),linkButton:(name,route)=>el('a',{route},name),replace:(node,...children)=>node.replaceChildren(...children),notify:text=>notes.push(text),safeMessage,
    send:async(payload,revision)=>{calls.push(['send',payload,revision]);return {conversation:snapshot({revision:revision+1,messages:pair(payload.text)})};},
    clear:async revision=>{calls.push(['clear',revision]);return {conversation:snapshot({revision:revision+1})};},read:async()=>{reads++;return snapshot();},isCurrent:()=>active,markDirty:value=>dirty.push(value),...overrides};
  const all=()=>{const walk=n=>[n,...n.children.filter(c=>c instanceof Element).flatMap(walk)];return walk(root);};
  const find=name=>all().find(n=>n.attrs['aria-label']===name||n.tag==='button'&&n.textContent===name);
  const click=async name=>{const node=find(name);assert.ok(node,name);if(!node.disabled)await node.attrs.click();};
  const type=value=>{const node=find('Сообщение помощнику');assert.equal(node.disabled,false);node.value=value;node.listeners.input?.();};
  return {root,calls,notes,dirty,all,find,click,type,render:createAssistantView(ui).renderAssistant,get reads(){return reads;},deactivate:()=>{active=false;}};
}

test('assistant validates complete server pairs and refuses incomplete or oversized history',()=>{
  assert.equal(assistantChatReady(snapshot()),true);assert.equal(assistantChatReady(snapshot({available:false,messages:pair()})),true);
  for(const patch of [{revision:null},{available:1},{busy:null},{messages:[{role:'user',text:'pending'}]},{messages:pair().reverse()},{messages:pair('', 'answer')},{messages:pair('hello','x'.repeat(4001))},{messages:Array.from({length:21},()=>pair()).flat()}])assert.equal(assistantChatReady(snapshot(patch)),false);
});

test('opening home and using a prompt does not perform a paid action',async()=>{
  const f=fixture();f.render(snapshot());assert.equal(f.find('Отправить').disabled,true);
  assert.deepEqual(f.all().filter(n=>n.tag==='a').map(n=>n.attrs.route),['context/personal','search']);
  await f.click('Составить план');assert.match(f.find('Сообщение помощнику').value,/Помоги составить план/);assert.equal(f.find('Отправить').disabled,false);assert.equal(f.dirty.at(-1),true);assert.equal(f.calls.length,0);assert.equal(f.reads,0);
});

test('conversation send includes only the current text and explicit model with server revision',async()=>{
  const f=fixture();f.render(snapshot({messages:pair('Старый вопрос','Старый ответ')}),{owner_model:'luna'});f.type('  Новый вопрос  ');
  await f.click('Отправить');assert.deepEqual(f.calls,[['send',{text:'Новый вопрос',model:'luna',conversation:true},3]]);
  assert.equal(f.find('Сообщение помощнику').value,'');assert.equal(f.dirty.at(-1),false);assert.match(f.root.textContent,/Тестовый ответ/);assert.equal(f.notes.length,1);
});

test('empty and over-limit messages cannot send; keyboard shortcut is explicit',async()=>{
  const f=fixture();f.render(snapshot());for(const text of ['  ','x'.repeat(3501)]){f.type(text);await f.click('Отправить');}
  assert.equal(f.calls.length,0);f.type('Достаточно коротко');let prevented=0;
  f.find('Сообщение помощнику').listeners.keydown({key:'Enter',preventDefault(){prevented++;}});assert.equal(f.calls.length,0);assert.equal(prevented,0);
  f.find('Сообщение помощнику').listeners.keydown({key:'Enter',ctrlKey:true,preventDefault(){prevented++;}});await new Promise(resolve=>setImmediate(resolve));assert.equal(f.calls.length,1);assert.equal(prevented,1);
});

test('an in-flight send disables duplicate sends, clear, reads and model changes',async()=>{
  let resolve,calls=0;const f=fixture({send:()=>{calls++;return new Promise(done=>{resolve=done;});}});f.render(snapshot({messages:pair()}));f.type('Следующий вопрос');
  const pending=f.click('Отправить');await f.click('Отправить');await f.click('Новый разговор');await f.click('Проверить разговор');
  assert.equal(calls,1);assert.equal(f.reads,0);assert.equal(f.find('Режим помощника').disabled,true);assert.equal(f.find('Сообщение помощнику').disabled,true);
  resolve({conversation:snapshot({revision:4,messages:pair('Следующий вопрос')})});await pending;assert.equal(f.find('Сообщение помощнику').disabled,false);
});

test('lost response preserves draft and requires an explicit read before any manual retry',async()=>{
  let attempts=0;const f=fixture({send:async()=>{attempts++;throw new ApiError('timeout','private response text');}});f.render(snapshot());f.type('Сохранить этот черновик');
  await f.click('Отправить');assert.equal(f.find('Сообщение помощнику').value,'Сохранить этот черновик');assert.equal(f.find('Отправить').disabled,true);assert.doesNotMatch(f.root.textContent,/private response text/);
  assert.match(f.root.textContent,/Повторный платный запрос не запускался/);await f.click('Отправить');assert.equal(attempts,1);
  await f.click('Проверить разговор');assert.equal(f.reads,1);assert.equal(attempts,1);assert.equal(f.find('Сообщение помощнику').value,'Сохранить этот черновик');assert.equal(f.find('Отправить').disabled,false);
});

test('a late voice transcript cannot be lost when the earlier text request succeeds',async()=>{
  let resolve;const f=fixture({send:()=>new Promise(done=>{resolve=done;}),voice:()=>null});f.render(snapshot());f.type('Исходный вопрос');const pending=f.click('Отправить');
  assert.equal(f.find('Голосовой ввод').disabled,true);const input=f.find('Сообщение помощнику');input.value='Исходный вопрос\nНовое голосовое уточнение';input.listeners.input();
  resolve({conversation:snapshot({revision:4,messages:pair('Исходный вопрос')})});await pending;assert.match(input.value,/Новое голосовое уточнение/);assert.equal(f.dirty.at(-1),true);assert.equal(f.find('Голосовой ввод').disabled,false);
});

test('unconfirmed or stale acknowledgement never clears the draft or claims success',async()=>{
  for(const result of [{answer:'unverified'},{conversation:snapshot({messages:pair('Текущий вопрос')})},{conversation:snapshot({revision:4,messages:pair('Другой вопрос')})}]){
    const f=fixture({send:async()=>result});f.render(snapshot());f.type('Текущий вопрос');await f.click('Отправить');assert.equal(f.find('Сообщение помощнику').value,'Текущий вопрос');assert.equal(f.notes.length,0);assert.equal(f.find('Отправить').disabled,true);
  }
});

test('read after a lost reply clears only the unchanged acknowledged draft and never sends again',async()=>{
  for(const edited of [false,true]){
    let attempts=0;const f=fixture({send:async()=>{attempts++;throw new ApiError('timeout','');},read:async()=>snapshot({revision:4,messages:pair('Сохранённый вопрос','Поздний ответ')})});
    f.render(snapshot());f.type('  Сохранённый вопрос  ');await f.click('Отправить');if(edited)f.type('Уже другое уточнение');
    await f.click('Проверить разговор');assert.equal(attempts,1);assert.match(f.root.textContent,/Поздний ответ/);assert.match(f.root.textContent,/Ответ предыдущего запроса получен/);
    assert.equal(f.find('Сообщение помощнику').value,edited?'Уже другое уточнение':'');assert.equal(f.dirty.at(-1),edited);assert.equal(f.find('Отправить').disabled,!edited);
  }
});

test('history refresh reveals a completed delayed response without another AI action',async()=>{
  const f=fixture({read:async()=>snapshot({revision:5,messages:pair('Ранее отправленный вопрос','Готовый поздний ответ')})});f.render(snapshot({busy:true}));f.type('Следующий черновик');
  assert.equal(f.find('Отправить').disabled,true);await f.click('Проверить разговор');assert.match(f.root.textContent,/Готовый поздний ответ/);assert.equal(f.find('Сообщение помощнику').value,'Следующий черновик');assert.equal(f.find('Отправить').disabled,false);assert.equal(f.calls.length,0);
});

test('disabled assistant keeps saved history readable and cannot send; invalid history has no composer',async()=>{
  const f=fixture();f.render(snapshot({available:false,messages:pair()}));f.type('Вопрос');await f.click('Отправить');assert.equal(f.calls.length,0);assert.match(f.root.textContent,/Тестовый ответ/);assert.match(f.root.textContent,/пока выключены/);
  const bad=fixture();bad.render({available:false});assert.equal(bad.find('Сообщение помощнику'),undefined);assert.match(bad.root.textContent,/Разговор пока недоступен/);
});

test('new conversation requires a confirmed newer empty snapshot and cancelled clearing keeps the draft',async()=>{
  const f=fixture();f.render(snapshot({messages:pair()}));f.type('Черновик');await f.click('Новый разговор');assert.deepEqual(f.calls,[['clear',3]]);assert.equal(f.find('Сообщение помощнику').value,'');assert.equal(f.find('Новый разговор').disabled,true);assert.equal(f.notes[0],'Начат новый разговор.');
  for(const result of [null,{conversation:snapshot()}]){const cancelled=fixture({clear:async()=>result});cancelled.render(snapshot({messages:pair()}));cancelled.type('Оставить');await cancelled.click('Новый разговор');assert.equal(cancelled.find('Сообщение помощнику').value,'Оставить');assert.match(cancelled.root.textContent,/Тестовый ответ/);assert.equal(cancelled.notes.length,0);}
});

test('late response cannot replace a later screen or clear its dirty state',async()=>{
  let resolve;const f=fixture({send:()=>new Promise(done=>{resolve=done;})});f.render(snapshot());f.type('Не потерять');const pending=f.click('Отправить');f.deactivate();resolve({conversation:snapshot({revision:4,messages:pair('Не потерять')})});await pending;
  assert.equal(f.find('Сообщение помощнику').value,'Не потерять');assert.equal(f.dirty.at(-1),true);assert.equal(f.notes.length,0);
});

test('message contents remain literal text and context disclosure only describes actual omissions',()=>{
  const f=fixture();f.render(snapshot({messages:pair('<img src=x onerror=secret()>','<script>private()</script>'),context_pairs_used:2,context_pairs_total:5}));
  assert.match(f.root.textContent,/<script>private\(\)<\/script>/);assert.equal(f.all().some(n=>['img','script'].includes(n.tag)),false);assert.match(f.root.textContent,/2 из 5 предыдущих обменов/);
  for(const patch of [{context_pairs_used:5,context_pairs_total:5},{context_pairs_used:7,context_pairs_total:5},{context_pairs_used:-1,context_pairs_total:5},{}])assert.equal(assistantContextCopy(patch),'');
});

async function appFunction(name){const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8');const start=source.indexOf('function '+name+'(');const following=source.slice(start+10);const match=/\n(?:async )?function /.exec(following);return source.slice(start,start+10+match.index);}
async function wrapper({agree=true,response}={}){
  const calls=[];let confirmed=0;const state={generation:1,authenticated:true,mutating:0,loading:false,bootstrap:{capabilities:{}},client:{action:async(...args)=>{calls.push(args);return response?response(...args):args[1].confirmation_token?{conversation:snapshot({revision:4})}:{confirmation:{token:'a'.repeat(20)}};},get:async()=>snapshot()}};
  const no=()=>{};const factory=runInNewContext((await appFunction('assistantView'))+';assistantView',{state,ApiError,current:gen=>state.authenticated&&state.generation===gen,requestError:()=>{state.authenticated=false;},confirm:async()=>{confirmed++;return agree;},createAssistantView:ui=>ui,el:no,button:no,linkButton:no,intro:no,notice:no,field:no,replace:no,root:{},toast:no,safeMessage,available:()=>true});
  return {ui:factory(),state,calls,get confirmed(){return confirmed;}};
}

test('app clear asks after server challenge then sends exactly its token with the same revision',async()=>{
  const f=await wrapper();const result=await f.ui.clear(3);assert.equal(f.confirmed,1);assert.equal(f.calls.length,2);assert.equal(f.calls[0][0],'assistant_chat_clear');assert.deepEqual(JSON.parse(JSON.stringify(f.calls[1])),['assistant_chat_clear',{confirmation_token:'a'.repeat(20)},3]);assert.equal(result.conversation.revision,4);assert.equal(f.state.mutating,0);
  const cancel=await wrapper({agree:false});assert.equal(await cancel.ui.clear(3),null);assert.equal(cancel.calls.length,1);assert.equal(cancel.state.mutating,0);
});

test('missing clear challenge, auth failure and concurrent wrapper mutations fail closed',async()=>{
  const invalid=await wrapper({response:()=>({message:'ok'})});await assert.rejects(()=>invalid.ui.clear(3),error=>error.code==='unknown');assert.equal(invalid.confirmed,0);
  const denied=await wrapper({response:()=>{throw new ApiError('unauthorized','',401);}});await assert.rejects(()=>denied.ui.send({text:'a'},3));assert.equal(denied.state.authenticated,false);assert.equal(denied.state.mutating,0);
  const busy=await wrapper();busy.state.mutating=1;await assert.rejects(()=>busy.ui.send({text:'a'},3),error=>error.code==='busy');assert.equal(busy.calls.length,0);
});

test('home and legacy ask routes only read settings and saved history',async()=>{
  const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8');const start=source.indexOf('async function loadRoute('),end=source.indexOf('\nasync function hydrateOverview(',start);const calls=[],renders=[],no=()=>{};
  const state={authenticated:true,generation:0,client:{get:async path=>{calls.push(path);return path==='/settings'?{owner_model:'auto'}:snapshot();}}};
  const load=runInNewContext(source.slice(start,end)+';loadRoute',{state,AbortController,normalizedRoute,freshnessLabel:()=>'',disposeVoice:no,disposeHome:no,setConnection:no,renderNavigation:no,replace:no,root:{setAttribute:no,removeAttribute:no,focus:no},el:no,routeParts:route=>route.split('/'),current:gen=>gen===state.generation,assistantView:()=>({renderAssistant:(...args)=>renders.push(args)}),window:{scrollTo:no},$:()=>({}),requestError:error=>{throw error;},intro:no});
  await load('overview');await load('ask');assert.deepEqual(calls,['/settings','/assistant_chat','/settings','/assistant_chat']);assert.equal(renders.length,2);assert.equal(normalizedRoute('desk'),'desk');
});

test('synthetic demo retains turns, rejects stale actions and clears only after confirmation',async()=>{
  const old=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{
    const demo=new DemoClient(),initial=await demo.get('/assistant_chat');assert.equal(initial.messages.length,0);
    const first=await demo.action('ask',{text:'Первая тестовая задача',model:'auto',conversation:true},initial.revision);const second=await demo.action('ask',{text:'Тестовое уточнение',model:'auto',conversation:true},first.conversation.revision);assert.equal(second.conversation.messages.length,4);assert.match(second.answer,/без обращения к ИИ/);
    await assert.rejects(()=>demo.action('ask',{text:'Повтор',model:'auto',conversation:true},initial.revision),error=>error.code==='stale');
    const challenge=await demo.action('assistant_chat_clear',{},second.conversation.revision);assert.equal((await demo.get('/assistant_chat')).messages.length,4);
    const cleared=await demo.action('assistant_chat_clear',{confirmation_token:challenge.confirmation.token},second.conversation.revision);assert.equal(cleared.conversation.messages.length,0);
  }finally{globalThis.location=old;}
});
