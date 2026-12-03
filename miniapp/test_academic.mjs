import test from 'node:test';
import assert from 'node:assert/strict';
import {academicReady,academicRule,academicSourcePayload,createAcademicViews} from './academic.mjs';

test('academic schema rejects unknown groups, unsafe fields and missing publishers',()=>{
  const value=academicRule({groups:'701-151, 701-152',courses:'3',subjects:'биохимия, анатомия',kinds:['экзамен']});
  assert.deepEqual(value.groups,['701-151','701-152']);
  for(const patch of [{groups:'@private'},{courses:'99'},{subjects:'<script>'},{kinds:['личные оценки']}])assert.throws(()=>academicRule({groups:'701-151',courses:'3',subjects:'биохимия',kinds:['экзамен'],...patch}));
  assert.throws(()=>academicSourcePayload('source','destination',true,value,[]));
  assert.throws(()=>academicSourcePayload('same','same',true,null,[]));
  assert.deepEqual(academicSourcePayload('source','destination',false,null,[]),{id:'source',destination_id:'destination',enabled:false,rule:null,publisher_ids:[],import_history:false});
});

test('academic unavailable or malformed data cannot display source controls',()=>{
  assert.equal(academicReady({available:false}),false);
  assert.equal(academicReady({available:true,revision:0,sources:[],catalog:[]}),true);
  assert.equal(academicReady({available:true,revision:0,sources:[],catalog:[{id:'../x',name:'x',kind:'group'}]}),false);
});

function fixture(){
  class Element{
    constructor(tag,attrs={}){this.tag=tag;this.attrs=attrs;this.children=[];this.listeners={};this.value=attrs.value||'';this.checked=!!attrs.checked;this.disabled=!!attrs.disabled;this.isConnected=true;}
    append(...nodes){this.children.push(...nodes.flat(Infinity).filter(n=>n!==false&&n!==null&&n!==undefined));}
    replaceChildren(...nodes){this.children=[];this.append(...nodes);}
    addEventListener(type,fn){this.listeners[type]=fn;}
    get textContent(){return this.children.map(n=>n.textContent??String(n)).join(' ');}
  }
  const root=new Element('main'),calls=[],notes=[];
  const el=(tag,attrs,...children)=>{const node=new Element(tag,attrs);node.append(...children);if(tag==='select')node.value=(node.children.find(n=>n.attrs.selected)||node.children[0])?.attrs?.value||'';return node;};
  const ui={root,el,button:(name,click)=>el('button',{click},name),card:(title,icon,children,action=null,className='')=>{assert.equal(typeof className,'string');return el('section',{},title,children,action);},intro:(...args)=>el('header',{},args),notice:t=>el('aside',{},t),field:(name,node)=>el('label',{},name,node),linkButton:label=>el('a',{},label),replace:(node,...children)=>node.replaceChildren(...children),notify:t=>notes.push(t),
    saveAcademic:async(...args)=>calls.push(args),reloadAcademic:async()=>{},confirm:async()=>true};
  const all=()=>{const walk=n=>[n,...n.children.filter(c=>c instanceof Element).flatMap(walk)];return walk(root);};
  return {root,calls,notes,all,render:createAcademicViews(ui).renderAcademic};
}

test('source addition defaults off and sends only explicit opaque identities',async()=>{
  const f=fixture();f.render({available:true,revision:5,sources:[],catalog:[{id:'source',name:'Учебный канал',kind:'channel'},{id:'destination',name:'Избранное',kind:'user',destination_allowed:true}]});
  const selects=f.all().filter(n=>n.tag==='select');selects[1].value='destination';
  const add=f.all().find(n=>n.tag==='button'&&n.textContent==='Добавить источник');add.attrs.click();await Promise.resolve();
  assert.equal(f.calls[0][0],'academic.source_save');assert.equal(f.calls[0][1].enabled,false);assert.equal(f.calls[0][1].rule,null);assert.equal(f.calls[0][2],5);
});

test('configured publisher and allowed schema saved at displayed revision',async()=>{
  const f=fixture();f.render({available:true,revision:7,catalog:[{id:'destination',name:'Избранное',kind:'user',destination_allowed:true}],sources:[{id:'source',name:'Источник',destination_id:'destination',enabled:true,publishers:[{id:'publisher',name:'Автор'}],publisher_ids:['publisher'],rule:{groups:['701-151'],courses:['3'],subjects:['биохимия'],kinds:['экзамен']}}]});
  f.all().find(n=>n.tag==='textarea').value='биохимия';
  const save=f.all().find(n=>n.tag==='button'&&n.textContent==='Сохранить источник');save.attrs.click();await Promise.resolve();
  assert.equal(f.calls[0][2],7);assert.deepEqual(f.calls[0][1].publisher_ids,['publisher']);assert.deepEqual(f.calls[0][1].rule.groups,['701-151']);
});

test('per-recipient grants preserve exact identity and revoke separately from categories',async()=>{
  const f=fixture();f.render({available:true,revision:8,catalog:[],recipient:{id:'person',source_ids:['source'],groups:['701-151'],courses:['3']},sources:[{id:'source',name:'Источник',destination_id:'destination',enabled:true,publishers:[],publisher_ids:[],rule:{groups:['701-151'],courses:['3'],subjects:['биохимия'],kinds:['экзамен']}}]});
  const save=f.all().find(n=>n.tag==='button'&&n.textContent==='Сохранить доступ');save.attrs.click();await Promise.resolve();
  assert.equal(f.calls[0][0],'academic.access_save');assert.equal(f.calls[0][1].recipient,'person');assert.deepEqual(f.calls[0][1].source_ids,['source']);assert.equal(f.calls[0][2],8);
  const revoke=f.all().find(n=>n.tag==='button'&&n.textContent==='Убрать личное разрешение');revoke.attrs.click();await Promise.resolve();
  assert.deepEqual(f.calls[1][1],{recipient:'person',source_ids:[],groups:[],courses:[],historical_sources:[]});
});

test('H1 private recipients absent from destination choices and B6 history opt-in is explicit',()=>{
  const f=fixture();f.render({available:true,revision:0,sources:[],catalog:[{id:'source',name:'Учебный канал',kind:'channel'},
    {id:'owner',name:'Избранное',kind:'user',destination_allowed:true},{id:'person',name:'Человек',kind:'user',destination_allowed:false}]});
  const destination=f.all().filter(n=>n.tag==='select')[1];
  assert.deepEqual(destination.children.map(n=>n.attrs.value),['source','owner']);
  const history=f.all().find(n=>n.attrs['aria-label']==='Загрузить старую историю без пересылки');
  assert.equal(history.checked,false);
  assert.match(f.root.textContent,/после запуска отдельного сборщика/);
});

test('H2 historical archives selected independently from live sources',async()=>{
  const f=fixture();f.render({available:true,revision:2,sources:[],catalog:[],historical_catalog:[{id:'council',name:'Старостат'},{id:'course1',name:'Курс 1'}],
    recipient:{id:'person',source_ids:[],groups:[],courses:[],historical_sources:['council']}});
  f.all().find(n=>n.tag==='button'&&n.textContent==='Сохранить доступ').attrs.click();await Promise.resolve();
  assert.deepEqual(f.calls[0][1].historical_sources,['council']);
  assert.deepEqual(f.calls[0][1].source_ids,[]);
});

test('source title is inert text and disabling precedes removal',async()=>{
  const f=fixture();f.render({available:true,revision:2,catalog:[],sources:[{id:'source',name:'<script>data</script>',destination_id:'destination',enabled:true,publishers:[],publisher_ids:[],rule:null,last_success:null}]});
  assert.match(f.root.textContent,/<script>data<\/script>/);
  const remove=f.all().find(n=>n.tag==='button'&&n.textContent==='Удалить сохранённый источник');await remove.attrs.click();
  assert.equal(f.calls.length,0);assert.match(f.notes[0],/Сначала выключите/);
});

test('category selection reads existing grants without saving and only saves explicit enabled sources',async()=>{
  const f=fixture();f.render({available:true,revision:12,catalog:[],sources:[
    {id:'course',name:'Курс',destination_id:'saved',enabled:true,publishers:[]},
    {id:'off',name:'Выключенный',destination_id:'saved',enabled:false,publishers:[]}],
    category_access:[{id:'students',name:'Студенты',source_ids:['course']},{id:'friends',name:'Друзья',source_ids:[]}],owner_source_ids:[]});
  const select=f.all().find(n=>n.attrs['aria-label']==='Категория с учебным доступом');
  const box=f.all().find(n=>n.attrs['aria-label']==='Разрешить категории: Курс');
  assert.equal(select.value,'students');assert.equal(box.checked,true);assert.equal(f.calls.length,0);
  assert.equal(f.all().some(n=>n.attrs['aria-label']==='Разрешить категории: Выключенный'),false);
  select.value='friends';select.listeners.change();assert.equal(box.checked,false);assert.equal(f.calls.length,0);
  box.checked=true;f.all().find(n=>n.tag==='button'&&n.textContent==='Сохранить доступ категории').attrs.click();await Promise.resolve();
  assert.deepEqual(f.calls[0],['academic.category_access_save',{category_id:'friends',source_ids:['course']},12]);
});

test('category revocation and personal question grants stay separate',async()=>{
  const f=fixture();f.render({available:true,revision:5,catalog:[],sources:[{id:'course',name:'Курс',destination_id:'saved',enabled:true,publishers:[]}],
    category_access:[{id:'students',name:'Студенты',source_ids:['course']}],owner_source_ids:['course']});
  f.all().find(n=>n.attrs['aria-label']==='Разрешить категории: Курс').checked=false;
  f.all().find(n=>n.tag==='button'&&n.textContent==='Сохранить доступ категории').attrs.click();await Promise.resolve();
  assert.deepEqual(f.calls[0],['academic.category_access_save',{category_id:'students',source_ids:[]},5]);
  assert.equal(f.all().find(n=>n.attrs['aria-label']==='Для моих вопросов: Курс').checked,true);
  f.all().find(n=>n.tag==='button'&&n.textContent==='Сохранить для моих вопросов').attrs.click();await Promise.resolve();
  assert.deepEqual(f.calls[1],['academic.owner_access_save',{source_ids:['course']},5]);
});
