import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {STYLE_CHOICES,PARAMETER_FIELDS,FEEDBACK_CHOICES,opaqueId,parametersFrom,personalizationAvailability,specialStateCopy,draftStateCopy,calibrationState,draftPermissions,stealthOverview,approvalQueueState,createPersonalizationViews,adaptationEvidenceCopy} from './personalization.mjs';

test('style evidence distinguishes manual speech, approved provenance and pending review without claiming training',()=>{
  const evidence={status:'available',manual_samples:6,approved_examples:{owner:2,history:1,ai:3},pending_review:4};
  assert.match(adaptationEvidenceCopy(evidence),/Подтверждённых ручных сообщений: 6/);
  assert.match(adaptationEvidenceCopy(evidence),/ваших 2, из истории 1, ИИ 3/);
  assert.match(adaptationEvidenceCopy(evidence),/Ожидают проверки: 4/);
  for(const invalid of [undefined,{}, {...evidence,status:'trained'}, {...evidence,manual_samples:-1}, {...evidence,pending_review:true}, {...evidence,approved_examples:{owner:2,history:1}}])assert.equal(adaptationEvidenceCopy(invalid),null);
  const f=fixture(),data=recipient();data.adaptation={enabled:false,version:1,versions:[],evidence};
  f.views.renderPersonalization(data);assert.match(f.root.textContent,/Сбор выключен/);assert.match(f.root.textContent,/Примеры для ответов подготовлены/);
  assert.match(f.root.textContent,/а не оценка качества ответов/);assert.equal(f.calls.length,0);
});

test('six separate styles never advertise flirt or troll as automatic',()=>{
  assert.deepEqual(STYLE_CHOICES.map(item=>item.id),['friendly','business','formal','organizer','flirt','troll']);
  assert.deepEqual(STYLE_CHOICES.filter(item=>item.manual).map(item=>item.id),['flirt','troll']);
  assert.equal(PARAMETER_FIELDS.length,10);assert.equal(FEEDBACK_CHOICES.length,6);
});

test('archive statistics are distinct from manual messages and approved quotations',()=>{
  const evidence={status:'available',manual_samples:0,approved_examples:{owner:0,history:0,ai:0},pending_review:0,historical_numeric_samples:40};
  const copy=adaptationEvidenceCopy(evidence);
  assert.match(copy,/Статистика манеры подготовлена/);
  assert.match(copy,/Подтверждённых ручных сообщений: 0/);
  assert.match(copy,/40 исходящих сообщений из архива, без цитат/);
  assert.match(copy,/из истории 0/);
  for(const value of [-1,true,501,'секрет'])assert.equal(adaptationEvidenceCopy({...evidence,historical_numeric_samples:value}),null);
});
test('missing server capabilities fail closed and not-ready is distinct from unavailable',()=>{
  assert.equal(personalizationAvailability({}).available,false);
  assert.deepEqual([personalizationAvailability({available:true}).available,personalizationAvailability({available:true}).ready],[true,false]);
  assert.equal(personalizationAvailability({available:true,ready:true}).ready,true);
});
test('parameters validate each independent dimension without carrying arbitrary input',()=>{
  const params=parametersFrom({warmth:3,formality:0,profanity:2,address:'vy',arbitrary:'secret'});
  assert.equal(params.warmth,3);assert.equal(params.formality,0);assert.equal(params.profanity,2);assert.equal(params.address,'vy');assert.equal(params.arbitrary,undefined);
  const invalid=parametersFrom({humor:4,initiative:-1,profanity:true,address:'private'});assert.equal(invalid.humor,1);assert.equal(invalid.initiative,1);assert.equal(invalid.profanity,0);assert.equal(invalid.address,'auto');
});
test('stopped and expired special modes explicitly do not resume silently',()=>{
  assert.match(specialStateCopy({special_state:'stopped_context'}).text,/сам не возобновится/);
  assert.equal(specialStateCopy({special_state:'manual',special_expires_at:1000},2000000).label,'Срок завершён');
  assert.equal(specialStateCopy({special_state:'manual',special_expires_at:3000},2000000).label,'Включён вручную');
  assert.equal(specialStateCopy({}).label,'Выключен');
});
test('calibration requires 3–5 situations and an actual unanswered prompt',()=>{
  assert.equal(calibrationState({status:'awaiting_answer',total:4,step:1,situation:'Что ответите?'}).canAnswer,true);
  for(const total of [0,2,6,'4'])assert.equal(calibrationState({status:'awaiting_answer',total,step:1,situation:'x'}).canAnswer,false);
  assert.equal(calibrationState({status:'complete',total:3,step:3,situation:'x'}).canAnswer,false);
});
test('draft controls require opaque identity, revision and explicit server permissions',()=>{
  const ready={id:'opaque_123',revision:0,state:'ready',body:'Сохранённый ответ',can_edit:true,can_send:true,can_reject:true};
  assert.deepEqual(draftPermissions(ready),{edit:true,send:true,reject:true});
  for(const state of ['prepared','sending','sent','delivered','rejected','cancelled','uncertain','other'])assert.deepEqual(draftPermissions({...ready,state}),{edit:false,send:false,reject:false});
  assert.equal(draftPermissions({...ready,id:'../other'}).send,false);assert.equal(draftPermissions({...ready,revision:undefined}).send,false);
  assert.equal(draftPermissions({...ready,can_send:undefined}).send,false);assert.match(draftStateCopy('uncertain').text,/Автоматического повтора нет/);
  assert.equal(opaqueId('@username'),false);
});
test('personalization presentation cannot persist, send data or execute provider text',async()=>{
  const source=await readFile(new URL('./personalization.mjs',import.meta.url),'utf8');
  for(const forbidden of [/innerHTML/,/localStorage/,/sessionStorage/,/\bfetch\(/,/\beval\(/,/new Function\(/])assert.doesNotMatch(source,forbidden);
});

function fixture(){
  class Element{
    constructor(tag,attrs={}){this.tag=tag;this.attrs=attrs;this.children=[];this.listeners={};this.dataset={};this.checked=attrs.checked===true;this.value=attrs.value||'';for(const [key,value]of Object.entries(attrs))if(key.startsWith('data-'))this.dataset[key.slice(5)]=value;}
    append(...nodes){this.children.push(...nodes.flat(Infinity).filter(value=>value!==null&&value!==undefined&&value!==false));if(this.tag==='select')this.value=this.children.find(item=>item.attrs?.selected)?.attrs.value||this.children[0]?.attrs.value||'';}
    replaceChildren(...nodes){this.children=[];this.append(...nodes);}
    setAttribute(key,value){this.attrs[key]=value;}
    addEventListener(event,fn,options={}){(this.listeners[event]||=[]).push({fn,capture:options.capture});}
    get textContent(){return this.text??this.children.map(item=>item.textContent??String(item)).join(' ');}
    set textContent(value){this.text=String(value);}
    async click(){let stopped=false;const event={currentTarget:this,stopImmediatePropagation:()=>{stopped=true;}};for(const entry of (this.listeners.click||[]).filter(item=>item.capture))await entry.fn(event);if(stopped)return;await this.attrs.onClick?.(event);for(const entry of (this.listeners.click||[]).filter(item=>!item.capture))await entry.fn(event);}
  }
  const calls=[],toasts=[],state={dirty:false},root=new Element('main');
  const el=(tag,attrs,...children)=>{const node=new Element(tag,attrs);node.append(...children);return node;};
  const button=(label,onClick,kind='',extra={})=>el('button',{onClick,class:kind,...extra},label);
  const actionButton=(label,action,payload,revision,options,kind)=>button(label,()=>{calls.push({action,payload:typeof payload==='function'?payload():payload,revision,options});},kind);
  const trackedArea=(text,limit,placeholder)=>el('textarea',{value:text,maxlength:limit,placeholder});
  const ui={el,button,actionButton,trackedArea,root,state,toast:value=>toasts.push(value),replace:(node,...children)=>node.replaceChildren(...children),card:(title,_icon,children)=>el('section',{},el('h2',{},title),children),intro:(title,text)=>el('header',{},title,text),notice:text=>el('aside',{},text),empty:(title,text)=>el('p',{},title,text),pill:text=>el('span',{},text),field:(title,node,hint)=>el('label',{},title,node,hint),linkButton:(label,route)=>button(label,()=>calls.push({route})),loadDraftPage:offset=>calls.push({offset})};
  const all=()=>{const scan=node=>[node,...(node.children||[]).filter(item=>typeof item==='object').flatMap(scan)];return scan(root);};
  return {views:createPersonalizationViews(ui),root,state,calls,toasts,all,click:async label=>{const found=all().find(node=>node.tag==='button'&&node.textContent===label);assert.ok(found,'Button '+label);await found.click();}};
}
const recipient=()=>({available:true,ready:true,id:'opaque_recipient',name:'Карточка владельца',revision:7,policy:{enabled:true,style:'auto',parameters:parametersFrom(),authority:{ordinary_reply:true,propose_walk:true},special_state:'off'},calibration:{round:0,complete:false,can_finish:false,question:'Учебная ситуация без готовых вариантов'},observed_examples:[],desired_examples:[]});
test('global personalization off remains visible without hiding exact-person controls or baseline rules',()=>{
 const f=fixture();f.views.renderPersonalization({available:true,ready:true,revision:4,global:{enabled:false,global_stealth:false},recipients:[]});
 assert.match(f.root.textContent,/Общие настройки персонализации выключены/);
 assert.match(f.root.textContent,/У отдельных людей могут действовать личные настройки/);
 assert.match(f.root.textContent,/Базовый формат ответов и уведомления о просьбах помочь сохраняются/);
 assert.match(f.root.textContent,/Выберите человека/);assert.equal(f.calls.length,0);
});
test('recipient mode buttons only select a style; explicit save activates exactly one named mode',async()=>{
  const f=fixture();f.views.renderPersonalization(recipient());
  await f.all().find(node=>node.dataset.style==='flirt').click();assert.equal(f.calls.length,0);await f.click('Включить «Флирт» на 20 минут');
  assert.equal(f.calls[0].action,'personalization.configure');assert.equal(f.calls[0].payload.id,'opaque_recipient');assert.equal(f.calls[0].payload.style,'flirt');assert.equal(f.calls[0].payload.manual_activation,true);assert.equal(f.calls[0].revision,7);
  assert.equal(f.calls[0].payload.name,undefined);assert.equal(f.calls[0].payload.author,undefined);
  await f.all().find(node=>node.dataset.style==='troll').click();assert.equal(f.all().filter(node=>node.dataset.style&&node.attrs['aria-pressed']==='true').length,1);
});
test('calibration first response is free text and cannot finish early or submit empty input',async()=>{
  const f=fixture();f.views.renderPersonalization(recipient());assert.equal(f.all().filter(node=>node.tag==='textarea').length,1);
  assert.equal(f.all().some(node=>node.tag==='button'&&/Завершить после/.test(node.textContent)),false);await f.click('Сохранить мой ответ');assert.equal(f.calls.length,0);
  const area=f.all().find(node=>node.tag==='textarea');area.value='Мой ответ своими словами';await f.click('Сохранить мой ответ');assert.deepEqual(f.calls[0].payload,{id:'opaque_recipient',text:'Мой ответ своими словами'});
});
test('only owner desired examples offer explicit style approval scoped to this person',async()=>{
  const f=fixture(),data=recipient();data.observed_examples=[{id:'observed_example',text:'Раньше писал так',origin:'owner',approved:false}];
  data.desired_examples=[{id:'desired_example',text:'Хочу отвечать так',origin:'owner',approved:false},{id:'edited_example',text:'Моя правка',origin:'owner_edit',approved:false},{id:'ai_example',text:'Предложение модели',origin:'ai',approved:false},{id:'approved_example',text:'Уже одобрен',origin:'owner',approved:true}];
  f.views.renderPersonalization(data);assert.equal(f.all().filter(node=>node.tag==='button'&&node.textContent==='Использовать манеру').length,2);assert.match(f.root.textContent,/Манера одобрена/);
  f.state.dirty=true;await f.click('Использовать манеру');assert.equal(f.calls.length,0);assert.match(f.toasts.at(-1),/Сначала сохраните/);
  f.state.dirty=false;await f.click('Использовать манеру');assert.deepEqual(f.calls[0].payload,{id:'opaque_recipient',example_id:'desired_example'});assert.equal(f.calls[0].revision,7);assert.equal(f.calls[0].action,'personalization.example_approve');
  assert.match(f.root.textContent,/Факты и обещания из примера не становятся разрешением/);
});
test('calibration demo allows approval without copying a different dialog example',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();await client.action('personalization.calibration_answer',{id:'demo_elena',text:'Свой ответ на ситуацию'},1);
    const data=await client.get('/personalization?id=demo_elena'),example=data.desired_examples[0];assert.equal(example.origin,'owner');assert.equal(example.approved,false);
    await assert.rejects(client.action('personalization.example_approve',{id:'demo_danil',example_id:example.id},data.revision),{code:'personalization_invalid'});
    await client.action('personalization.example_approve',{id:'demo_elena',example_id:example.id},data.revision);
    assert.equal((await client.get('/personalization?id=demo_elena')).desired_examples[0].approved,true);assert.equal((await client.get('/personalization?id=demo_danil')).desired_examples.length,0);
  }finally{globalThis.location=previous;}
});
test('adaptation toggle rollback and deletion use shown identity and revision without hidden writes',async()=>{
  const f=fixture(),data=recipient();data.adaptation={enabled:true,version:7,versions:[{version:7},{version:5}]};
  data.desired_examples=[{id:'example_manual',text:'Синтетический пример',origin:'owner',approved:true}];
  f.views.renderPersonalization(data);assert.equal(f.calls.length,0);
  await f.click('Отключить адаптацию');assert.equal(f.calls.at(-1).action,'personalization.adaptation');
  assert.deepEqual(f.calls.at(-1).payload,{id:data.id,enabled:false});assert.equal(f.calls.at(-1).revision,7);
  await f.click('Вернуть эту версию');assert.deepEqual(f.calls.at(-1).payload,{id:data.id,version:5});
  await f.click('Удалить пример');assert.equal(f.calls.at(-1).action,'personalization.example_delete');assert.deepEqual(f.calls.at(-1).payload,{id:data.id,example_id:'example_manual'});
  f.state.dirty=true;const before=f.calls.length;await f.click('Отключить адаптацию');await f.click('Вернуть эту версию');await f.click('Удалить пример');assert.equal(f.calls.length,before);
  assert.match(f.root.textContent,/без обучения модели и отдельных запросов ИИ/);
});
test('draft sending previews the exact saved body and blocks unsaved edits before any request',async()=>{
  const f=fixture(),draft={id:'opaque_draft',recipient_id:'opaque_recipient',recipient_name:'Карточка для владельца',revision:3,state:'ready',body:'Только текст ответа',can_edit:true,can_send:true,can_reject:true};
  f.views.renderDraft(draft);const area=f.all().find(node=>node.tag==='textarea');area.value='Несохранённая правка';f.state.dirty=true;await f.click('Одобрить и отправить');assert.equal(f.calls.length,0);
  area.value=draft.body;f.state.dirty=false;await f.click('Одобрить и отправить');assert.equal(f.calls[0].action,'draft.send');assert.deepEqual(f.calls[0].payload,{id:'opaque_draft'});assert.equal(f.calls[0].options.reviewedDraft,true);assert.equal(f.calls[0].options.confirmation,undefined);assert.equal(area.value,'Только текст ответа');assert.match(f.root.textContent,/Карточка для владельца/);
  await f.click('Не мой стиль');assert.equal(f.calls.at(-1).payload.tag,'not_mine');assert.equal(f.calls.at(-1).options.refresh,false);
});
test('unavailable and blocked draft screens do not expose operative controls',()=>{
  const f=fixture();f.views.renderPersonalization({available:true,ready:false});assert.match(f.root.textContent,/Нужна настройка/);assert.equal(f.all().some(node=>node.tag==='textarea'),false);
  f.views.renderDraft({id:'opaque_draft',revision:1,state:'ready',body:'Проверить',can_edit:true,can_send:false,can_reject:true,blocked_reason:'Нужна проверка'});assert.equal(f.all().some(node=>node.tag==='button'&&node.textContent==='Одобрить и отправить'),false);assert.match(f.root.textContent,/Нужна проверка/);
});

test('troll intensity is independent from profanity in submitted recipient settings',async()=>{
  const f=fixture(),data=recipient();data.policy.parameters=parametersFrom({troll_intensity:3,profanity:0});f.views.renderPersonalization(data);
  const selects=f.all().filter(node=>node.tag==='select');assert.equal(selects.length,11);
  await f.click('Сохранить настройки');
  assert.equal(f.calls[0].payload.parameters.troll_intensity,3);assert.equal(f.calls[0].payload.parameters.profanity,0);
  assert.equal(parametersFrom({troll_intensity:4}).troll_intensity,1);
});

test('single mode has no signature or mode switch and saves only style enablement and model',async()=>{
  for(const value of [undefined,true,false]){
    const f=fixture();f.views.renderPersonalization({available:true,ready:true,revision:4,global:{enabled:true,global_stealth:false,signature_enabled:value},recipients:[]});
    const checks=f.all().filter(node=>node.tag==='input'&&node.attrs.type==='checkbox');assert.equal(checks.length,1);assert.equal(checks[0].checked,true);
    checks[0].checked=false;await f.click('Сохранить общие настройки');
    assert.equal(f.calls[0].action,'personalization.global');assert.deepEqual(f.calls[0].payload,{enabled:false,stealth_model:'auto'});assert.equal(f.calls[0].revision,4);
  }
});

test('stealth model selection is explicit and per-person inheritance does not grant authority',async()=>{
  const f=fixture();f.views.renderPersonalization({available:true,ready:true,revision:4,global:{enabled:true,global_stealth:true,stealth_model:'sol'},recipients:[]});
  const global=f.all().find(node=>node.attrs['aria-label']==='Модель в стелсе');assert.equal(global.value,'sol');global.value='luna';
  await f.click('Сохранить общие настройки');assert.equal(f.calls[0].payload.stealth_model,'luna');
  f.views.renderPersonalization(recipient());const person=f.all().find(node=>node.attrs['aria-label']==='Модель в стелсе');assert.equal(person.value,'inherit');person.value='auto';
  await f.click('Сохранить настройки');assert.equal(f.calls.at(-1).payload.stealth_model,'auto');assert.deepEqual(f.calls.at(-1).payload.authority,{ordinary_reply:true,propose_walk:true});
  assert.match(f.root.textContent,/Выполнение заданий и выдача материалов/);
  const ready={available:true,ready:true,revision:2,global:{enabled:true,global_stealth:true},stealth_model:'luna',stealth_model_ready:true};
  assert.equal(stealthOverview(ready,true).model,'Режим: Стандартный');assert.equal(stealthOverview({...ready,stealth_model:'auto'},true).model,'Режим: Авто');
});

test('sent result with bookkeeping warning replaces draft controls and cannot resend',async()=>{
  const f=fixture(),draft={id:'opaque_draft',revision:3,state:'ready',body:'Готовый ответ',can_edit:true,can_send:true,can_reject:true,doc_verification:'not_needed'};
  f.views.renderDraft(draft);assert.doesNotMatch(f.root.textContent,/not_needed/);await f.click('Одобрить и отправить');
  await f.calls[0].options.onResult({delivery_state:'sent',warning:'sent_bookkeeping_incomplete',message:'Ответ отправлен'});
  assert.match(f.root.textContent,/Ответ уже отправлен/);assert.match(f.root.textContent,/Повторная отправка заблокирована/);
  assert.equal(f.all().some(node=>node.tag==='button'&&node.textContent==='Одобрить и отправить'),false);
  assert.deepEqual(draftPermissions({...draft,delivery_state:'sent'}),{edit:false,send:false,reject:false});
});

test('draft text limit matches server UTF-16 bound and rejects oversized edits',async()=>{
  const f=fixture();f.views.renderDraft({id:'opaque_draft',revision:3,state:'ready',body:'Ответ',can_edit:true});
  const area=f.all().find(node=>node.tag==='textarea');assert.equal(area.attrs.maxlength,3500);area.value='x'.repeat(3501);await f.click('Сохранить правку');assert.equal(f.calls.length,0);
  area.value='x'.repeat(3500);await f.click('Сохранить правку');assert.equal(f.calls[0].action,'draft.edit');
});

test('frontend action and feedback contracts match server adapter',async()=>{
  const service=await readFile(new URL('../personalization_service.py',import.meta.url),'utf8');
  for(const action of ['personalization.global','personalization.configure','personalization.calibration_answer','personalization.calibration_finish','draft.edit','draft.send','draft.reject','draft.feedback'])assert.ok(service.includes(`'${action}'`),action);
  const tags=service.match(/tags = \{([^}]+)\}/)[1].match(/'[^']+'/g).map(value=>value.slice(1,-1));assert.deepEqual(FEEDBACK_CHOICES.map(item=>item.id),tags);
});

test('overview stealth is active only after all server conditions are confirmed',()=>{
  const ready={available:true,ready:true,revision:2,stealth_only:true,global:{enabled:true,global_stealth:true,stealth_wait_seconds:120,timing_auto_enabled:true},stealth_model:'sol',stealth_model_ready:true};
  assert.equal(stealthOverview(ready,true).active,true);assert.equal(stealthOverview(ready,true).wait,'2 мин');assert.equal(stealthOverview(ready,true).model,'Режим: Для сложных задач');
  assert.equal(stealthOverview({},true).known,false);assert.equal(stealthOverview({...ready,revision:undefined},true).known,false);
  for(const enabled of [false,undefined])assert.equal(stealthOverview(ready,enabled).active,false);
  assert.equal(stealthOverview({...ready,global:{...ready.global,enabled:false}},true).active,true);
  assert.equal(stealthOverview({...ready,global:{...ready.global,timing_auto_enabled:undefined}},true).active,false);
  assert.equal(stealthOverview({...ready,stealth_model_ready:false},true).active,false);assert.match(stealthOverview({...ready,stealth_model_ready:false},true).model,/автоматической замены нет/);
  assert.equal(stealthOverview({...ready,stealth_model:undefined},true).model,'Модель стелса не подтверждена');
});

test('overview provides navigation only and never toggles mode, signatures or personal styles',async()=>{
  for(const selected of [false,true]){
    const f=fixture();f.root.append(f.views.overviewStealthCard({available:true,ready:true,revision:8,global:{enabled:false,global_stealth:selected,signature_enabled:false,stealth_wait_seconds:120},stealth_model:'sol',stealth_model_ready:true},true));
    assert.equal(f.all().some(node=>node.tag==='input'),false);assert.equal(f.all().some(node=>/Включить стелс|Выключить стелс/.test(node.textContent)),false);
    await f.click('Манера общения');assert.equal(f.calls.at(-1).route,'personalization');assert.equal(f.calls.some(item=>item.action),false);
  }
  const missing=fixture();missing.root.append(missing.views.overviewStealthCard({available:false},true));assert.equal(missing.all().some(node=>node.textContent==='Включить стелс'),false);
});

test('two response settings links share equal touch targets with no tiny variant',()=>{
  const f=fixture();f.root.append(f.views.overviewStealthCard({available:true,ready:true,revision:8,global:{enabled:true,global_stealth:false},stealth_model:'auto',stealth_model_ready:true},true));
  const grid=f.all().find(node=>String(node.attrs.class).includes('stealth-actions'));
  assert.equal(grid.children.length,2);assert.ok(grid.children.every(node=>node.tag==='button'));
  for(const node of grid.children)assert.doesNotMatch(String(node.attrs.class),/small/);
});

test('response timing entry navigates without rewriting the selected mode or sending an action',async()=>{
  const f=fixture();f.root.append(f.views.overviewStealthCard({available:true,ready:true,revision:8,global:{enabled:true,global_stealth:false},stealth_model:'auto',stealth_model_ready:true},true));
  await f.click('Паузы ответов');assert.equal(f.state.timingMode,undefined);
  assert.equal(f.calls.at(-1).route,'timing');assert.equal(f.calls.some(item=>item.action),false);
});
test('confirmed timing disable prevents active overview and legacy wait is not claimed as applied',()=>{
  const data={available:true,ready:true,revision:1,stealth_model:'sol',stealth_model_ready:true,global:{enabled:true,global_stealth:true,timing_auto_enabled:false,timing_configured:false,stealth_wait_seconds:0}};
  const status=stealthOverview(data,true);assert.equal(status.active,false);assert.match(status.label,/на паузе/);assert.equal(status.waitConfigured,false);assert.equal(status.wait,'Сразу');
  const f=fixture();f.root.append(f.views.overviewStealthCard(data,true));assert.match(f.root.textContent,/ещё не применены/);assert.doesNotMatch(f.root.textContent,/Общее ожидание:/);
});

test('feedback preserves draft availability and cannot discard unsaved edits or send a message',async()=>{
  const f=fixture();f.views.renderDraft({id:'opaque_draft',revision:3,state:'ready',body:'Серверный текст',can_edit:true,can_send:true,can_reject:true});
  f.all().find(node=>node.tag==='textarea').value='Моя несохранённая правка';f.state.dirty=true;await f.click('Не мой стиль');assert.equal(f.calls.length,0);
  assert.equal(f.all().find(node=>node.tag==='textarea').value,'Моя несохранённая правка');assert.equal(f.state.dirty,true);
  f.all().find(node=>node.tag==='textarea').value='Серверный текст';f.state.dirty=false;
  assert.match(f.root.textContent,/Использовать как образец/);
  assert.match(f.root.textContent,/именно этот текст.*только если адаптация включена/);
  assert.match(f.root.textContent,/При выключенной адаптации сохранится только оценка/);
  assert.match(f.root.textContent,/Редактирование и одобрение сами по себе не обучают/);
  await f.click('Использовать как образец');await f.calls[0].options.onResult({message:'Сохранено'});
  assert.equal(f.calls[0].action,'draft.feedback');assert.equal(f.calls[0].payload.tag,'use');assert.match(f.root.textContent,/Ответ ещё не отправлен/);
  assert.equal(f.all().some(node=>node.tag==='button'&&node.textContent==='Одобрить и отправить'),true);
});

test('home approval entry distinguishes loading, failure, real zero and pending total',async()=>{
  assert.match(approvalQueueState({}).label,/Проверяем/);assert.match(approvalQueueState({status:'error',pending_count:0}).label,/Не удалось/);
  for(const count of [undefined,-1,'2',NaN])assert.equal(approvalQueueState({status:'ready',available:true,ready:true,pending_count:count}).count,undefined);
  const empty=approvalQueueState({status:'ready',available:true,ready:true,pending_count:0});assert.equal(empty.count,0);assert.equal(empty.text,'Ответов, ожидающих согласования, пока нет. Обновите экран, чтобы проверить новые.');assert.doesNotMatch(empty.text,/Все ответы согласованы|автоматически/);
  const f=fixture();f.root.append(f.views.overviewApprovalCard({status:'ready',available:true,ready:true,pending_count:73}));
  assert.match(f.root.textContent,/На согласовании/);assert.match(f.root.textContent,/73/);await f.click('Проверить и отправить ответы');assert.deepEqual(f.calls,[{route:'drafts'}]);
});

test('queue exposes full exact response and recipient and approval never adds a signature or changes payload',async()=>{
  const f=fixture(),body='Начало\n'+('Содержательная часть. '.repeat(80))+'\nКонец';
  const item={id:'opaque_first',recipient_name:'Синтетический адресат',recipient_username:'fixture_user',revision:19,state:'ready',body,can_send:true,can_edit:true,can_reject:true};
  f.views.renderDrafts({available:true,ready:true,pending_count:62,items:[item],has_more:true,next_offset:50});
  const preview=f.all().find(node=>node.attrs.class==='draft-preview body-text');assert.equal(preview.textContent,body);assert.match(f.root.textContent,/@fixture_user/);assert.match(f.root.textContent,/62/);await f.click('Следующие ответы');assert.deepEqual(f.calls.pop(),{offset:50});
  await f.click('Одобрить и отправить');assert.deepEqual(f.calls[0].payload,{id:'opaque_first'});assert.equal(f.calls[0].revision,19);assert.equal(f.calls[0].options.reviewedDraft,true);
  await f.calls[0].options.onResult({delivery_state:'sent'});assert.equal(f.root.textContent.includes(body),false);assert.match(f.root.textContent,/61/);
  assert.equal(f.all().some(node=>node.tag==='button'&&node.textContent==='Одобрить и отправить'),false);
});

test('unverified source requires unchecked visible acknowledgement and extra confirmation bound to exact body',async()=>{
  const f=fixture(),draft={id:'opaque_unverified',recipient_name:'Адресат',revision:5,state:'ready',body:'Предварительный ответ',can_send:true,requires_verification_ack:true,doc_verification:'unavailable'};
  f.views.renderDrafts({available:true,ready:true,pending_count:1,items:[draft]});assert.match(f.root.textContent,/Источник не проверен/);assert.equal(f.all().some(node=>node.tag==='button'&&node.textContent==='Одобрить и отправить'),false);
  f.views.renderDraft(draft);const ack=f.all().find(node=>node.tag==='input'&&node.attrs.type==='checkbox');assert.equal(ack.checked,false);await f.click('Одобрить и отправить');assert.equal(f.calls.length,0);
  ack.checked=true;await f.click('Одобрить и отправить');assert.deepEqual(f.calls[0].payload,{id:'opaque_unverified',acknowledge_unverified_source:true});assert.equal(f.calls[0].options.reviewedDraft,false);assert.match(f.calls[0].options.confirmation[1],/Адресат[\s\S]*Предварительный ответ/);
  ack.checked=false;assert.equal(f.calls[0].options.reviewStillCurrent(),false);
});

test('missing or oversized saved body never offers approval despite a malformed permission response',()=>{
  for(const body of [undefined,'',' ',3500,'x'.repeat(3501)])assert.equal(draftPermissions({id:'opaque',revision:1,state:'ready',can_send:true,body}).send,false);
});

test('synthetic unverified-source draft requires a real boolean acknowledgement and exact one-use confirmation',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs'),client=new DemoClient(),queue=await client.get('/drafts');
    const draft=queue.items.find(item=>item.requires_verification_ack===true);assert.ok(draft);assert.equal(draft.can_send,true);assert.equal(draft.doc_verification,'unavailable');
    for(const value of [undefined,false,'true',1]){
      await assert.rejects(client.action('draft.send',{id:draft.id,...(value!==undefined?{acknowledge_unverified_source:value}:{})},draft.revision),{code:typeof value==='boolean'||value===undefined?'draft_document_unverified':'invalid_request'});
      assert.equal(client.confirmations.size,0);assert.equal((await client.get('/drafts?id='+draft.id)).draft.state,'ready');
    }
    const payload={id:draft.id,acknowledge_unverified_source:true},first=await client.action('draft.send',payload,draft.revision);
    assert.ok(first.confirmation.token);assert.equal((await client.get('/drafts?id='+draft.id)).draft.state,'ready');
    await assert.rejects(client.action('draft.send',{...payload,id:queue.items.find(item=>item.id!==draft.id).id,confirmation_token:first.confirmation.token},draft.revision),{code:'stale'});
    assert.equal((await client.get('/drafts?id='+draft.id)).draft.state,'ready');
    const review=await client.action('draft.send',payload,draft.revision),result=await client.action('draft.send',{...payload,confirmation_token:review.confirmation.token},draft.revision);
    assert.equal(result.delivery_state,'sent');assert.match(result.message,/Никакое сообщение.*не отправлялось/);
    const sent=(await client.get('/drafts?id='+draft.id)).draft;assert.equal(sent.owner_reviewed_unverified,true);assert.equal(sent.doc_verification,'unavailable');assert.equal((await client.get('/drafts')).pending_count,1);
    await assert.rejects(client.action('draft.send',{...payload,confirmation_token:review.confirmation.token},result.revision),{code:'personalization_draft_invalid'});
  }finally{globalThis.location=previous;}
});

test('demo global updates preserve omitted flags and match timing and delivery DTOs',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs');const client=new DemoClient(),before=await client.get('/personalization');
    await client.action('personalization.global',{enabled:false,signature_enabled:false},before.revision);let data=await client.get('/personalization');
    await client.action('personalization.global',{global_stealth:true},data.revision);data=await client.get('/personalization');
    assert.equal(data.global.enabled,false);assert.equal(data.global.signature_enabled,false);assert.equal(data.global.global_stealth,true);assert.equal(data.stealth_model,'sol');
    const settings=await client.get('/settings');assert.equal(settings.wait_for_owner,false);assert.equal(data.global.timing_configured,false);assert.equal(settings.stealth_only,true);assert.equal(settings.global_stealth,true);assert.equal(settings.normal_wait_seconds,300);assert.equal(settings.stealth_wait_seconds,120);
    const timing=await client.get('/timing');assert.equal(timing.effective.mode,'stealth');assert.equal(data.stealth_only,true);
    const fresh=new DemoClient(),draft=(await fresh.get('/drafts')).items[0];const confirm=await fresh.action('draft.send',{id:draft.id},draft.revision);
    const result=await fresh.action('draft.send',{id:draft.id,confirmation_token:confirm.confirmation.token},draft.revision);assert.equal(result.delivery_state,'sent');assert.match(result.message,/Никакое сообщение.*не отправлялось/);
    assert.equal((await fresh.get('/drafts?id='+draft.id)).draft.state,'sent');
  }finally{globalThis.location=previous;}
});
