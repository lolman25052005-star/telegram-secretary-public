import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createExportViews,exportsReady,exportStatus} from './exports.mjs';
import {normalizedRoute} from './api.mjs';

const snapshot=()=>({available:true,revision:17,
  catalog:[{id:'selected_chat',name:'Учебная группа',kind:'group'},{id:'next_chat',name:'Тестовый контакт',kind:'user'}],
  chats:[{id:'selected_chat',name:'Учебная группа',enabled:true,scheduled:false}],jobs:[]});
const job=patch=>({id:'job_1',name:'Учебная группа',status:'queued',error:'',part_count:0,sent_parts:0,cutoff:1793268000,...patch});
test('storage cleanup keeps export history in the local demo',async()=>{
  const saved=globalThis.location;
  globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs');
    const client=new DemoClient();
    const initial=await client.get('/storage');
    const copy=initial.exports.items.find(item=>item.id&&item.bytes>0);
    const payload={id:copy.id};
    const ask=await client.action('storage.delete',payload,initial.revision);
    assert.equal((await client.get('/storage')).exports.copy_bytes,initial.exports.copy_bytes);
    await client.action('storage.delete',{...payload,confirmation_token:ask.confirmation.token},initial.revision);
    const final=await client.get('/storage');
    assert.equal(final.exports.copy_bytes,initial.exports.copy_bytes-copy.bytes);
    assert.equal(final.exports.source_bytes,initial.exports.source_bytes);
    assert.equal(final.exports.items.length,initial.exports.items.length);
  }finally{globalThis.location=saved;}
});
function fixture(overrides={}){
  class Element{
    constructor(tag,attrs={}){this.tag=tag;this.attrs=attrs;this.children=[];this.listeners={};this.value=attrs.value||'';this.checked=!!attrs.checked;this.disabled=!!attrs.disabled;}
    append(...nodes){this.children.push(...nodes.flat(Infinity).filter(n=>n!==false&&n!==null&&n!==undefined));}
    replaceChildren(...nodes){this.children=[];this.append(...nodes);}
    addEventListener(type,fn){this.listeners[type]=fn;}
    get textContent(){return this.children.map(n=>n.textContent??String(n)).join(' ');}
  }
  const root=new Element('main'),calls=[],notes=[],errors=[],dirty=[];let reloads=0,active=true;
  const el=(tag,attrs={},...children)=>{const node=new Element(tag,attrs);node.append(...children);if(tag==='select')node.value=(node.children.find(n=>n.attrs.selected)||node.children[0])?.attrs?.value||'';return node;};
  const ui={root,el,button:(name,click)=>el('button',{click},name),card:(title,icon,children)=>el('section',{},title,children),intro:(title,description,eyebrow,actions)=>el('header',{},title,description,eyebrow,actions),notice:(text,kind)=>el('aside',{kind},text),field:(name,node)=>el('label',{},name,node),linkButton:name=>el('a',{},name),replace:(node,...children)=>node.replaceChildren(...children),notify:text=>notes.push(text),
    saveExport:async(...args)=>{calls.push(args);},reloadExports:async()=>{reloads++;},reportExportError:error=>errors.push(error),isCurrent:()=>active,markDirty:value=>dirty.push(value),...overrides};
  const all=()=>{const walk=n=>[n,...n.children.filter(c=>c instanceof Element).flatMap(walk)];return walk(root);};
  const find=name=>all().find(n=>n.attrs['aria-label']===name||n.tag==='button'&&n.textContent===name);
  const click=async name=>{const node=find(name);assert.ok(node,name);if(!node.disabled)await node.attrs.click();};
  const change=(name,value)=>{const node=find(name);assert.ok(node,name);assert.equal(node.disabled,false);if(node.tag==='input')node.checked=value;else node.value=value;return node.listeners.change?.();};
  return {root,calls,notes,errors,dirty,all,find,click,change,render:createExportViews(ui).renderExports,get reloads(){return reloads;},deactivate:()=>{active=false;}};
}

test('export snapshot validation rejects malformed identities, revisions, counts and duplicate chats',()=>{
  assert.equal(exportsReady(snapshot()),true);
  for(const patch of [{available:false},{revision:undefined},{catalog:[{id:'../escape',name:'x',kind:'group'}]},{chats:[{id:'chat',name:'x',enabled:1,scheduled:false}]},{jobs:[job({sent_parts:1})]},{jobs:[job({cutoff:Infinity})]},{jobs:[job({status:'surprise'})]}])assert.equal(exportsReady({...snapshot(),...patch}),false);
  const value=snapshot();value.chats.push({...value.chats[0]});assert.equal(exportsReady(value),false);
});

test('unavailable or unverifiable exports expose no mutation controls',()=>{
  for(const data of [{available:false}, {...snapshot(),revision:null}]){const f=fixture();f.render(data);assert.equal(f.all().filter(n=>n.tag==='button').length,0);assert.equal(f.calls.length,0);}
});

test('adding a chat is explicit, uses its opaque identity and does not enable scheduled exports',async()=>{
  const f=fixture();f.render(snapshot());assert.equal(f.calls.length,0);
  await f.click('Подключить выбранный чат');
  assert.deepEqual(f.calls,[['exports.select',{id:'next_chat',enabled:true,scheduled:false},17]]);
  assert.equal(f.reloads,1);assert.match(f.notes[0],/сохранены/);
});

test('scheduled changes must be saved before requests and cannot discard another form implicitly',async()=>{
  const f=fixture();f.render(snapshot());
  f.change('Повторять вместе со сводками',true);
  assert.equal(f.find('Запросить выгрузку сейчас').disabled,true);
  assert.equal(f.find('Новый чат для выгрузок').disabled,true);
  assert.equal(f.find('Настройка подключённого чата').disabled,true);
  assert.equal(f.calls.length,0);
  await f.click('Сохранить настройки');
  assert.deepEqual(f.calls,[['exports.select',{id:'selected_chat',enabled:true,scheduled:true},17]]);
  assert.equal(f.reloads,1);assert.equal(f.dirty.at(-1),false);
  assert.match(f.root.textContent,/остановит незавершённые/);
});

test('disabled chat cannot request export and its schedule remains inert until enabled and saved',async()=>{
  const data=snapshot();data.chats[0]={...data.chats[0],enabled:false,scheduled:true};
  const f=fixture();f.render(data);
  assert.equal(f.find('Повторять вместе со сводками').disabled,true);
  await f.click('Запросить выгрузку сейчас');assert.equal(f.calls.length,0);
  f.change('Разрешить выгрузки этого чата',true);
  assert.equal(f.find('Повторять вместе со сводками').disabled,false);
  assert.equal(f.find('Запросить выгрузку сейчас').disabled,true);
  await f.click('Сохранить настройки');
  assert.deepEqual(f.calls[0][1],{id:'selected_chat',enabled:true,scheduled:true});
});

test('reset restores saved selection without an API action',async()=>{
  const f=fixture();f.render(snapshot());f.change('Разрешить выгрузки этого чата',false);
  await f.click('Отменить изменения');
  assert.equal(f.find('Разрешить выгрузки этого чата').checked,true);assert.equal(f.find('Запросить выгрузку сейчас').disabled,false);
  assert.equal(f.calls.length,0);assert.equal(f.dirty.at(-1),false);
});

test('manual request names only the selected chat, rereads state, and claims queue rather than delivery',async()=>{
  const f=fixture();f.render(snapshot());await f.click('Запросить выгрузку сейчас');
  assert.deepEqual(f.calls,[['exports.request',{id:'selected_chat'},17]]);assert.equal(f.reloads,1);
  assert.match(f.notes[0],/в очередь/);assert.match(f.notes[0],/Доставка пока не подтверждена/);
});

test('lost request response stays locked until a fresh read, without retry or success toast',async()=>{
  let calls=0;const error={code:'network'};
  const f=fixture({saveExport:async()=>{calls++;throw error;}});f.render(snapshot());
  await f.click('Запросить выгрузку сейчас');await f.click('Запросить выгрузку сейчас');
  assert.equal(calls,1);assert.equal(f.find('Запросить выгрузку сейчас').disabled,true);
  assert.deepEqual(f.errors,[error]);assert.equal(f.reloads,0);assert.equal(f.notes.length,0);
});

test('late acknowledgement cannot change another page or expose a stale success',async()=>{
  let finish;const pending=new Promise(resolve=>{finish=resolve;});
  const f=fixture({saveExport:()=>pending});f.render(snapshot());
  const operation=f.click('Запросить выгрузку сейчас');f.deactivate();finish({});await operation;
  assert.equal(f.reloads,0);assert.equal(f.notes.length,0);assert.equal(f.errors.length,0);
});

test('all delivery states are distinct, unknown errors are not printed and names stay plain text',()=>{
  const f=fixture();const data=snapshot();data.jobs=['queued','collecting','ready','sent','blocked','cancelled','uncertain'].map((status,index)=>job({id:'job_'+index,status,error:'secret diagnostic',name:'<img src=x onerror=alert(1)>'}));f.render(data);
  assert.match(f.root.textContent,/Доставка не подтверждена/);assert.match(f.root.textContent,/Отправка всех частей/);assert.match(f.root.textContent,/МСК/);
  assert.equal(f.root.textContent.includes('secret diagnostic'),false);assert.equal(f.all().some(n=>n.tag==='img'||n.tag==='script'),false);
  assert.match(exportStatus(job({status:'blocked',error:'storage_limit'})).description,/хранилища/);
  assert.notEqual(exportStatus(job({status:'ready'})).label,exportStatus(job({status:'sent'})).label);
});

test('exports route is linked under settings and its module is served in app and loopback preview',async()=>{
  assert.equal(normalizedRoute('exports'),'exports');
  const app=await readFile(new URL('./app.mjs',import.meta.url),'utf8');
  assert.match(app,/linkButton\('Выгрузки чатов','exports'/);assert.match(app,/state\.client\.get\('\/exports',signal\)/);
  for(const path of ['../miniapp_server.py','./demo_server.py'])assert.match(await readFile(new URL(path,import.meta.url),'utf8'),/exports\.mjs/);
});
