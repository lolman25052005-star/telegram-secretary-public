import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createTimingView,timingPayload,timingReady,waitDuration} from './timing.mjs';
import {normalizedRoute} from './api.mjs';

const data=()=>({available:true,ready:true,revision:4,global_revision:4,configured:true,global:{auto_enabled:true,normal_wait_seconds:300,stealth_wait_seconds:120,normal_owner_pause_seconds:0,stealth_owner_pause_seconds:0,burst_seconds:6},overrides:null,effective:{auto_enabled:true,normal_wait_seconds:300,stealth_wait_seconds:120,normal_owner_pause_seconds:0,stealth_owner_pause_seconds:0,burst_seconds:6,wait_for_owner:true,legacy_timing:false},limits:{wait_min:0,wait_max:3600,wait_step:1,burst_min:0,burst_max:60,burst_step:1},blocked_by_emergency_pause:false});
function fixture(){
  class Element{
    constructor(tag,attrs={}){this.tag=tag;this.attrs=attrs;this.children=[];this.listeners={};this.dataset={};this.checked=attrs.checked===true;this.value=attrs.value??'';for(const [key,value]of Object.entries(attrs))if(key.startsWith('data-'))this.dataset[key.slice(5)]=value;}
    append(...nodes){this.children.push(...nodes.flat(Infinity).filter(value=>value!==null&&value!==undefined&&value!==false));}
    replaceChildren(...nodes){this.children=[];this.append(...nodes);}
    setAttribute(key,value){this.attrs[key]=value;}
    addEventListener(event,fn){(this.listeners[event]||=[]).push(fn);}
    get textContent(){return this.text??this.children.map(item=>item.textContent??String(item)).join(' ');}
    set textContent(value){this.text=String(value);}
    async emit(type){if(this.disabled)return;await this.attrs['on'+type[0].toUpperCase()+type.slice(1)]?.({currentTarget:this});for(const fn of this.listeners[type]||[])await fn({currentTarget:this});}
  }
  const calls=[],state={dirty:false},root=new Element('main');
  const el=(tag,attrs,...children)=>{const node=new Element(tag,attrs);node.append(...children);return node;};
  const button=(label,onClick,kind='',extra={})=>el('button',{onClick,class:kind,...extra},label);
  const ui={el,button,root,state,replace:(node,...children)=>node.replaceChildren(...children),card:(title,_icon,children)=>el('section',{},title,children),intro:(title,text)=>el('header',{},title,text),notice:text=>el('aside',{},text),field:(title,node,hint)=>el('label',{},title,node,hint),linkButton:(label,route)=>button(label,()=>calls.push({route})),actionButton:(label,action,payload,revision)=>button(label,()=>calls.push({action,payload:typeof payload==='function'?payload():payload,revision}))};
  const all=()=>{const scan=node=>[node,...(node.children||[]).filter(item=>typeof item==='object').flatMap(scan)];return scan(root);};
  return {render:createTimingView(ui),root,state,calls,all,byLabel:label=>all().find(node=>node.attrs['aria-label']===label),click:async label=>{const node=all().find(node=>node.tag==='button'&&node.textContent===label);assert.ok(node,label);await node.emit('click');}};
}
test('timing accepts confirmed bounded state; missing, partial and corrupt DTOs fail closed',()=>{
  const original=data();assert.equal(timingReady(original),true);
  for(const item of [{},{...original,ready:false},{...original,revision:-1},{...original,global:{}},{...original,effective:{...original.effective,normal_wait_seconds:-1}},{...original,effective:{...original.effective,burst_seconds:61}},{...original,id:'../bad'},{...original,id:'opaque_person',global_revision:undefined}])assert.equal(timingReady(item),false);
  assert.equal(waitDuration(0),'Сразу');assert.equal(waitDuration(300),'5 мин');assert.equal(waitDuration(121),'2 мин 1 сек');assert.equal(waitDuration(undefined),'Не получено');
});
test('global and person payloads cannot carry unrelated permissions or silently enable persona',()=>{
  const original=data(),draft={...original.effective,normal_wait_seconds:0,burst_seconds:0,enabled:true,global_stealth:true,signature_enabled:false};
  assert.deepEqual(timingPayload(original,draft),{auto_enabled:true,normal_wait_seconds:0,stealth_wait_seconds:120,normal_owner_pause_seconds:0,stealth_owner_pause_seconds:0,burst_seconds:0});
  assert.deepEqual(timingPayload({...original,id:'opaque_person'}, {...draft,inherit:true}),{id:'opaque_person',global_revision:4,auto_enabled:null,normal_wait_seconds:null,stealth_wait_seconds:null,normal_owner_pause_seconds:null,stealth_owner_pause_seconds:null,burst_seconds:null});
  for(const change of [{normal_wait_seconds:3601},{burst_seconds:61},{auto_enabled:undefined},{stealth_wait_seconds:1.5}])assert.throws(()=>timingPayload(original,{...draft,...change}),/timing_invalid/);
});
test('one set of sliders changes active stealth timing only on Save and preserves legacy values',async()=>{
  const f=fixture();f.render(data());const wait=f.byLabel('Ожидание владельца'),burst=f.byLabel('Пауза сбора серии сообщений');
  assert.equal(f.all().filter(node=>node.attrs.type==='range').length,3);wait.value='0';await wait.emit('input');burst.value='0';await burst.emit('input');assert.equal(f.calls.length,0);
  assert.equal(wait.value,'0');assert.equal(wait.attrs['aria-valuetext'],'Сразу');
  assert.equal(f.all().some(node=>node.tag==='button'&&['Обычный','Стелс'].includes(node.textContent)),false);
  assert.match(f.root.textContent,/Ждать моего ответа: Сразу/);await f.click('Сохранить паузы');assert.deepEqual(f.calls[0],{action:'timing.configure',revision:4,payload:{auto_enabled:true,normal_wait_seconds:300,stealth_wait_seconds:0,normal_owner_pause_seconds:0,stealth_owner_pause_seconds:0,burst_seconds:0}});assert.equal(f.state.dirty,true);
});

test('manual pause edits active mode while preserving legacy pause and explicit zero survives reload',async()=>{
  const f=fixture(),original=data();original.effective.normal_owner_pause_seconds=900;original.effective.stealth_owner_pause_seconds=60;
  f.render(original);const pause=f.byLabel('Пауза после моего сообщения'),exact=f.byLabel('Точная пауза после моего сообщения в секундах');
  assert.equal(pause.value,'60');
  exact.value='0';await exact.emit('input');assert.equal(pause.value,'0');assert.equal(pause.attrs['aria-valuetext'],'Без паузы');
  assert.equal(f.calls.length,0);await f.click('Сохранить паузы');const payload=f.calls[0].payload;
  assert.equal(payload.stealth_owner_pause_seconds,0);assert.equal(payload.normal_owner_pause_seconds,900);
  assert.equal(payload.stealth_wait_seconds,120);assert.equal(payload.burst_seconds,6);
  f.render({...original,revision:5,effective:{...original.effective,...payload}});
  assert.equal(f.byLabel('Пауза после моего сообщения').value,'0');
  assert.match(f.root.textContent,/всегда отменяет/);assert.match(f.root.textContent,/не складываются/);assert.match(f.root.textContent,/без отдельной задержки/);
  assert.match(f.root.textContent,/бот не сохраняет и не обрабатывает новые входящие/);assert.match(f.root.textContent,/отложенного ответа не будет/);assert.match(f.root.textContent,/с первого нового сообщения после её окончания/);assert.match(f.root.textContent,/Ноль сразу снимает эту паузу/);assert.doesNotMatch(f.root.textContent,/сохраняются и ждут|все три ожидания/);
  assert.match(f.root.textContent,/отложенного ответа не будет/);assert.match(f.root.textContent,/не возвращает пропущенные сообщения в очередь/);
  for(const value of [-1,3601,0.5,true])assert.throws(()=>timingPayload(original,{...original.effective,stealth_owner_pause_seconds:value}),/timing_invalid/);
});

test('inherited manual pauses disable both controls and reset both overrides',async()=>{
  const f=fixture(),original={...data(),id:'opaque_person',revision:2};original.global.normal_owner_pause_seconds=60;original.global.stealth_owner_pause_seconds=15;
  f.render(original);assert.equal(f.byLabel('Пауза после моего сообщения').disabled,true);
  assert.equal(f.byLabel('Точная пауза после моего сообщения в секундах').disabled,true);
  assert.equal(f.byLabel('Пауза после моего сообщения').value,'15');
  await f.click('Сохранить паузы');assert.equal(f.calls[0].payload.normal_owner_pause_seconds,null);assert.equal(f.calls[0].payload.stealth_owner_pause_seconds,null);
});

test('active stealth opens its own wait and precise entries cannot swap timing fields',async()=>{
  const f=fixture(),original=data();original.effective.mode='stealth';f.render(original);
  const wait=f.byLabel('Ожидание владельца'),exact=f.byLabel('Точное ожидание владельца в секундах'),burst=f.byLabel('Точная пауза серии в секундах');
  assert.equal(wait.value,'120');assert.match(f.root.textContent,/Ждать моего ответа: 2 мин/);
  exact.value='17';await exact.emit('change');burst.value='3';await burst.emit('change');
  await f.click('Сохранить паузы');assert.deepEqual(f.calls[0].payload,{auto_enabled:true,normal_wait_seconds:300,stealth_wait_seconds:17,normal_owner_pause_seconds:0,stealth_owner_pause_seconds:0,burst_seconds:3});
  for(const value of ['', '-1','3601','0.5','bad']){exact.value=value;await exact.emit('change');assert.equal(exact.value,'17');}
  assert.equal(exact.value,'17');exact.value='0';await exact.emit('change');
  await f.click('Сохранить паузы');assert.equal(f.calls.at(-1).payload.normal_wait_seconds,300);assert.equal(f.calls.at(-1).payload.stealth_wait_seconds,0);
});

test('precise numeric typing saves on input without requiring blur or change',async()=>{
  const f=fixture(),original=data();original.effective.mode='stealth';f.render(original);
  const wait=f.byLabel('Точное ожидание владельца в секундах'),burst=f.byLabel('Точная пауза серии в секундах');
  wait.value='0';await wait.emit('input');burst.value='3';await burst.emit('input');await f.click('Сохранить паузы');
  assert.deepEqual(f.calls[0].payload,{auto_enabled:true,normal_wait_seconds:300,stealth_wait_seconds:0,normal_owner_pause_seconds:0,stealth_owner_pause_seconds:0,burst_seconds:3});
  assert.equal(f.byLabel('Ожидание владельца').value,'0');assert.equal(f.byLabel('Пауза сбора серии сообщений').value,'3');
  wait.value='';await wait.emit('input');await assert.rejects(f.click('Сохранить паузы'),/timing_invalid/);assert.equal(f.calls.length,1);
});

test('server active timing survives reload and stale client mode selection cannot switch it',async()=>{
  const f=fixture();f.state.timingMode={scope:'global',selected:'normal_wait_seconds'};f.render(data());
  const wait=f.byLabel('Точное ожидание владельца в секундах');wait.value='0';await wait.emit('input');await f.click('Сохранить паузы');
  const saved={...data(),revision:5,effective:{...data().effective,stealth_wait_seconds:0,mode:'stealth'}};f.render(saved);
  assert.equal(f.byLabel('Точное ожидание владельца в секундах').value,'0');assert.match(f.root.textContent,/Ждать моего ответа: Сразу/);
  f.render({...data(),id:'opaque_person',effective:{...data().effective,mode:'normal'}});
  assert.match(f.root.textContent,/Ждать моего ответа: 5 мин/);assert.equal(f.byLabel('Ожидание владельца').value,'300');
});
test('person inheritance disables all timing controls, sends nulls and never clears emergency pause',async()=>{
  const f=fixture(),original={...data(),id:'opaque_person',name:'Fixture',revision:9,blocked_by_emergency_pause:true};f.render(original);
  assert.match(f.root.textContent,/не снимает эту паузу/);assert.equal(f.byLabel('Ожидание владельца').disabled,true);assert.equal(f.byLabel('Пауза сбора серии сообщений').disabled,true);
  await f.click('Сохранить паузы');assert.deepEqual(f.calls[0].payload,{id:'opaque_person',global_revision:4,auto_enabled:null,normal_wait_seconds:null,stealth_wait_seconds:null,normal_owner_pause_seconds:null,stealth_owner_pause_seconds:null,burst_seconds:null});assert.equal(f.calls[0].revision,9);
  const inherit=f.all().find(node=>node.tag==='input'&&node.attrs.type==='checkbox'&&!node.disabled);inherit.checked=false;await inherit.emit('change');assert.equal(f.byLabel('Ожидание владельца').disabled,false);
  const enabled=f.all().find(node=>node.tag==='label'&&node.textContent.trim()==='Разрешить автоматические ответы').children[0];enabled.checked=false;await enabled.emit('change');await f.click('Сохранить паузы');assert.equal(f.calls.at(-1).payload.auto_enabled,false);assert.equal(f.calls.at(-1).payload.normal_wait_seconds,300);
});
test('legacy proposal is explicitly not applied and unavailable response offers no operative save',()=>{
  const f=fixture();f.render({...data(),configured:false});assert.match(f.root.textContent,/ещё не применены/);assert.match(f.root.textContent,/прежние таймеры действуют до сохранения/);
  f.render({available:false,ready:false});assert.equal(f.all().some(node=>node.attrs.type==='range'),false);assert.equal(f.all().some(node=>node.textContent==='Сохранить паузы'),false);
});
test('legacy fractional burst is readable and unchanged save never rounds it in a write',async()=>{
  const f=fixture(),original=data();original.global.burst_seconds=4.5;original.effective.burst_seconds=4.5;assert.equal(timingReady(original),true);f.render(original);
  assert.match(f.root.textContent,/точная пауза 4,5 сек/);await f.click('Сохранить паузы');assert.equal(Object.hasOwn(f.calls[0].payload,'burst_seconds'),false);
  const burst=f.byLabel('Пауза сбора серии сообщений');burst.value='0';await burst.emit('input');await f.click('Сохранить паузы');assert.equal(f.calls[1].payload.burst_seconds,0);
  assert.throws(()=>timingPayload(original,{...original.effective,burst_seconds:4.7}),/timing_invalid/);
});
test('master auto-off is visible without overwriting the saved person permission',async()=>{
  const f=fixture(),original={...data(),id:'opaque_person',overrides:{auto_enabled:true,normal_wait_seconds:50,stealth_wait_seconds:null,burst_seconds:3}};original.global.auto_enabled=false;original.effective.auto_enabled=false;f.render(original);
  assert.match(f.root.textContent,/Личное разрешение не обходит общий запрет/);await f.click('Сохранить паузы');assert.equal(f.calls[0].payload.auto_enabled,true);assert.equal(f.calls[0].payload.normal_wait_seconds,50);
});
test('timing navigation remains private and never performs direct requests or browser persistence',async()=>{
  assert.equal(normalizedRoute('timing'),'timing');assert.equal(normalizedRoute('timing/opaque_123'),'timing/opaque_123');assert.equal(normalizedRoute('timing/../private'),'overview');
  const source=await readFile(new URL('./timing.mjs',import.meta.url),'utf8');for(const forbidden of [/innerHTML/,/localStorage/,/sessionStorage/,/\bfetch\(/,/\beval\(/])assert.doesNotMatch(source,forbidden);
});
test('synthetic demo applies timing with independent revisions and rejects stale inheritance',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'127.0.0.1',search:'?demo=1',protocol:'http:'};
  try{
    const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();client.personalGlobal.enabled=false;const first=await client.get('/timing');assert.equal(first.configured,false);
    const person=await client.get('/timing?id=demo_elena');await client.action('timing.configure',{auto_enabled:false,normal_wait_seconds:0,stealth_wait_seconds:15,normal_owner_pause_seconds:0,stealth_owner_pause_seconds:0,burst_seconds:0},first.revision);
    await assert.rejects(client.action('timing.configure',{id:person.id,global_revision:person.global_revision,auto_enabled:null},person.revision),{code:'stale'});
    const current=await client.get('/timing?id=demo_elena');assert.equal(current.effective.auto_enabled,false);assert.equal(current.effective.normal_wait_seconds,0);
    await client.action('timing.configure',{id:current.id,global_revision:current.global_revision,auto_enabled:true,normal_wait_seconds:20,burst_seconds:6},current.revision);
    const after=await client.get('/timing?id=demo_elena');assert.equal(after.effective.auto_enabled,false);assert.equal(after.overrides.auto_enabled,true);assert.equal(after.effective.stealth_wait_seconds,15);assert.equal(client.revision,1);assert.equal(client.replyDrafts[0].state,'ready');assert.equal(client.settings.enabled,true);
  }finally{globalThis.location=previous;}
});
