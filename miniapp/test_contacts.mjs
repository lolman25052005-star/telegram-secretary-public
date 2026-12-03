import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {runInNewContext} from 'node:vm';
import {ContactSelection,contactsReady,contactQuery,contactStateCopy,contactSyncCopy,categoryMembersPayload,createContactViews,createRecipientPicker,privacyQuery} from './contacts.mjs';

const person=(id='person_a',extra={})=>({id,name:'Тестовый контакт',username:'test_person',link_state:'unlinked',category_ids:[],privacy_recipients:[],...extra});
const page=(extra={})=>({revision:4,items:[person()],categories:[{id:'category_a',name:'Учебная группа',count:2}],total:1,offset:0,limit:30,next_offset:null,...extra});
function fixture(){
  class Element{
    constructor(tag,attrs={}){this.tag=tag;this.attrs=attrs;this.children=[];this.listeners={};this.checked=attrs.checked===true;this.disabled=attrs.disabled===true;this.value=attrs.value??'';}
    append(...nodes){this.children.push(...nodes.flat(Infinity).filter(value=>value!==null&&value!==undefined&&value!==false));}
    replaceChildren(...nodes){this.children=[];delete this.text;this.append(...nodes);}
    setAttribute(key,value){this.attrs[key]=value;}
    addEventListener(event,fn){(this.listeners[event]||=[]).push(fn);}
    get textContent(){return this.text??this.children.map(item=>item.textContent??String(item)).join(' ');}
    set textContent(value){this.text=String(value);}
    async emit(type,extra={}){if(this.disabled)return;const event={currentTarget:this,preventDefault(){},...extra};await this.attrs['on'+type[0].toUpperCase()+type.slice(1)]?.(event);for(const fn of this.listeners[type]||[])await fn(event);}
  }
  const calls=[],loads=[],routes=[],pickers=[],confirmations=[],state={dirty:false,contactFilters:{query:'',category:'',offset:0}},root=new Element('main');let accept=true;
  const el=(tag,attrs,...children)=>{const node=new Element(tag,attrs);node.append(...children);if(tag==='select'&&attrs?.value===undefined)node.value=(node.children.find(child=>child.attrs?.selected)||node.children[0])?.attrs?.value||'';return node;};
  const button=(label,onClick,kind='',extra={})=>el('button',{onClick,class:kind,...extra},label);
  const ui={el,button,root,state,replace:(node,...children)=>node.replaceChildren(...children),card:(title,_icon,children)=>el('section',{},title,children),intro:(title,text)=>el('header',{},title,text),notice:text=>el('aside',{},text),field:(title,node,hint)=>el('label',{},title,node,hint),linkButton:(label,route)=>button(label,()=>routes.push(route)),
    actionButton:(label,action,payload,revision,options={})=>button(label,()=>calls.push({action,payload:typeof payload==='function'?payload():payload,revision,options})),
    navigate:route=>routes.push(route),reloadContacts:async query=>loads.push({...query}),openContactPicker:async p=>pickers.push(p),confirm:async(...args)=>{confirmations.push(args);return accept;}};
  const all=()=>{const scan=node=>[node,...(node.children||[]).filter(item=>typeof item==='object').flatMap(scan)];return scan(root);};
  return {ui,render:createContactViews(ui).renderContacts,root,state,calls,loads,routes,pickers,confirmations,setAccept:value=>{accept=value;},all,byLabel:label=>all().find(node=>node.attrs['aria-label']===label),click:async label=>{const node=all().find(node=>node.tag==='button'&&node.textContent===label);assert.ok(node,label);await node.emit('click');}};
}

test('per-person voice is explicit, defaults to text and preserves independent revision',async()=>{
  const f=fixture();f.render(page({items:[person('person_a',{voice_reply:{available:true,enabled:false,revision:7}})]}),'person_a');
  const select=f.byLabel('Формат ответа');assert.equal(select.value,'text');assert.equal(f.calls.length,0);
  assert.match(f.root.textContent,/Синтетический голос с подписью ИИ/);assert.match(f.root.textContent,/согласования — текстом/);
  select.value='voice';await select.emit('change');await f.click('Сохранить формат');
  assert.deepEqual(f.calls[0].payload,{id:'person_a',enabled:true,voice_revision:7});
  assert.equal(f.calls[0].action,'contact.voice_reply');assert.equal(f.calls[0].revision,4);
});

test('missing voice contract has no fabricated control and unavailable server is explicit',()=>{
  const f=fixture();f.render(page(),'person_a');assert.equal(f.byLabel('Формат ответа'),undefined);
  f.render(page({items:[person('person_a',{voice_reply:{available:false,enabled:true,revision:1}})]}),'person_a');
  assert.match(f.root.textContent,/Озвучка пока выключена на сервере/);
});

test('fact recipient search preserves grants outside pages and labels selected pending accounts',async()=>{
  const f=fixture(),p={id:'recipient_hidden',name:'Скрытый поиском',connection_id:'connection_a',pending:true};let changed=0;
  const picker=createRecipientPicker({...f.ui,loadPage:async args=>({recipients:[{id:'recipient_new',name:'Другой',connection_id:args.connection}],offset:30,next_offset:null})},{selectedIds:[p.id],selectedRecipients:[p],connectionId:'connection_a',initialPage:{recipients:[],offset:0,next_offset:30},onChange:()=>{changed++;}});
  f.root.append(picker.node);assert.deepEqual(picker.values(),[p.id]);assert.match(f.root.textContent,/Скрытый поиском · ожидает диалога/);
  await f.click('Следующие получатели');assert.deepEqual(picker.values(),[p.id]);const check=f.byLabel('Разрешить факт: Другой');check.checked=true;await check.emit('change');assert.deepEqual(picker.values(),[p.id,'recipient_new']);assert.equal(changed,1);
  await f.click('Скрытый поиском · ожидает диалога ×');assert.deepEqual(picker.values(),['recipient_new']);assert.equal(changed,2);
});

test('recipient search rejects stale responses and never renders a different connection',async()=>{
  const f=fixture(),pending=[];let active=true;
  const picker=createRecipientPicker({...f.ui,loadPage:args=>new Promise(resolve=>pending.push({args,resolve}))},{connectionId:'scope_a',initialPage:{recipients:[]},isCurrent:()=>active});f.root.append(picker.node);
  const old=picker.load(),fresh=picker.load(30);
  pending[1].resolve({recipients:[{id:'new',name:'Новая страница',connection_id:'scope_a'},{id:'foreign',name:'Чужое подключение',connection_id:'scope_b'}],offset:30,next_offset:null});await fresh;
  pending[0].resolve({recipients:[{id:'old',name:'Старый поиск',connection_id:'scope_a'}]});await old;
  assert.match(f.root.textContent,/Новая страница/);assert.doesNotMatch(f.root.textContent,/Старый поиск|Чужое подключение/);
  const cancelled=picker.load();active=false;pending[2].resolve({recipients:[{id:'late',name:'После ухода',connection_id:'scope_a'}]});await cancelled;assert.doesNotMatch(f.root.textContent,/После ухода/);
  picker.dispose();await picker.load();assert.equal(pending.length,3);
});

test('recipient selection survives failed search and scope-query parameters are encoded',async()=>{
  const f=fixture();const picker=createRecipientPicker({...f.ui,loadPage:async()=>{throw Error('network');}},{selectedIds:['offpage'],initialPage:{recipients:[]}});f.root.append(picker.node);await picker.load();assert.deepEqual(picker.values(),['offpage']);assert.match(f.root.textContent,/Ранее выбранные люди сохранены/);
  assert.equal(privacyQuery({query:'@some &connection=x',connection:'scope_a',offset:30}),'/privacy?offset=30&query=%40some+%26connection%3Dx&connection=scope_a');
  for(const args of [{connection:'../escape'},{offset:5001},{id:'x&query=foo'}])assert.throws(()=>privacyQuery(args));
});

async function privacyFixture(data,{accept=true}={}){
  const f=fixture();f.setAccept(accept);const errors=[],requests=[];
  f.state.generation=1;f.state.authenticated=true;f.state.client={get:async path=>{requests.push(path);return {recipients:[],offset:0,next_offset:null};}};
  const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8'),fn=source.slice(source.indexOf('function renderPrivacy('),source.indexOf('function renderArchives('));
  const render=runInNewContext(fn+';renderPrivacy',{...f.ui,card:(title,icon,body,action)=>f.ui.card(title,icon,[body,action]),rows:items=>Array.isArray(items)?items:[],initials:()=>'',list:(items,render,empty)=>items.length?items.map(render):empty,empty:(...text)=>f.ui.notice(text.join(' ')),pill:text=>f.ui.el('span',{},text),trackedArea:value=>f.ui.el('textarea',{value}),createRecipientPicker,privacyQuery,current:()=>f.state.authenticated,requestError:error=>{errors.push(error);f.state.authenticated=false;},toast(){},loadPrivacyPage(){}});
  render(data);return {...f,errors,requests,render};
}

test('actual fact editor preserves offpage grants and fixes existing connection',async()=>{
  const data={revision:8,connections:[{id:'scope_a',label:'A'},{id:'scope_b',label:'B'}],recipients:[],facts:[{id:'fact_a',connection_id:'scope_a',label:'Факт',text:'Синтетическая справка',level:'selected',allowed_recipient_ids:['offpage'],selected_recipients:[{id:'offpage',name:'Вне поиска',connection_id:'scope_a',pending:true}]}]};
  const f=await privacyFixture(data);await f.click('Изменить');await Promise.resolve();assert.equal(f.byLabel('Подключение для факта').disabled,true);assert.match(f.root.textContent,/Вне поиска · ожидает диалога/);
  await f.click('Сохранить факт');const payload=f.calls[0].payload;assert.equal(payload.connection_id,'scope_a');assert.deepEqual(Array.from(payload.allowed_recipient_ids),['offpage']);assert.equal(payload.id,'fact_a');assert.ok(f.requests.every(path=>path.includes('connection=scope_a')));
});

test('new fact scope change asks before clearing chosen account and cancelled change keeps exact scope',async()=>{
  const data={revision:4,connections:[{id:'scope_a',label:'A'},{id:'scope_b',label:'B'}],recipients:[],facts:[]};
  const f=await privacyFixture(data);f.state.client.get=async path=>({recipients:[{id:path.includes('scope_a')?'person_a':'person_b',name:'Проверенный',connection_id:path.includes('scope_a')?'scope_a':'scope_b'}],offset:0,next_offset:null});
  await f.click('Добавить факт');const scope=f.byLabel('Подключение для факта');scope.value='scope_a';await scope.emit('change');await Promise.resolve();
  const box=f.byLabel('Разрешить факт: Проверенный');box.checked=true;await box.emit('change');assert.match(f.root.textContent,/Выбрано: 1/);
  f.setAccept(false);scope.value='scope_b';await scope.emit('change');assert.equal(scope.value,'scope_a');assert.match(f.root.textContent,/Выбрано: 1/);
  f.setAccept(true);scope.value='scope_b';await scope.emit('change');await Promise.resolve();assert.equal(scope.value,'scope_b');assert.match(f.root.textContent,/Выбрано: 0/);assert.match(f.confirmations.at(-1)[1],/другому подключению/);
});

test('privacy search auth failure clears app authentication; no connection cannot save a fact',async()=>{
  const empty=await privacyFixture({revision:0,connections:[],recipients:[],facts:[]});await empty.click('Добавить факт');await empty.click('Сохранить факт');assert.equal(empty.calls.length,0);assert.match(empty.root.textContent,/Сначала подключите Telegram/);
  const f=await privacyFixture({revision:0,connections:[{id:'scope_a',label:'A'}],recipients:[],facts:[]});f.state.client.get=async()=>{throw {code:'expired_session'};};await f.click('Добавить факт');await new Promise(resolve=>setImmediate(resolve));assert.equal(f.state.authenticated,false);assert.equal(f.errors[0].code,'expired_session');
});

test('demo categories retain independent grants, support paging/search, and require delete confirmation',async()=>{
  const original=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();let data=await client.get('/contacts?offset=0');assert.equal(contactsReady(data),true);assert.equal(data.items.length,30);assert.equal(data.next_offset,30);
    const end=await client.get('/contacts?offset=30');assert.ok(end.items.length>0);assert.equal((await client.get('/contacts?query=%40maria')).items[0].id,'contact_pending');
    const before=(await client.get('/privacy')).facts[0].allowed_recipient_ids;
    await client.action('contact.category_members',{id:'demo_category_students',add_ids:['contact_pending'],remove_ids:[]},client.revision);
    assert.deepEqual((await client.get('/privacy')).facts[0].allowed_recipient_ids,before);
    assert.equal((await client.get('/contacts?id=contact_pending')).items[0].category_ids[0],'demo_category_students');
    const prepared=await client.action('contact.category_delete',{id:'demo_category_students'},client.revision);assert.ok(prepared.confirmation);
    await client.action('contact.category_delete',{id:'demo_category_students',confirmation_token:prepared.confirmation.token},client.revision);
    assert.deepEqual((await client.get('/privacy')).facts[0].allowed_recipient_ids,before);assert.equal((await client.get('/contacts?id=contact_pending')).items[0].category_ids.length,0);
  }finally{globalThis.location=original;}
});

test('unavailable and malformed pages never produce editing controls',()=>{
  assert.equal(contactsReady(page()),true);
  for(const data of [{},{...page(),revision:-1},{...page(),total:5001},{...page(),limit:100},page({items:[person('bad/id')]}),page({items:[person(),person()]}),page({items:[person('x',{link_state:'guessed'})]}),page({items:[person('x',{privacy_recipients:[{id:'recipient',label:'Scope',pending:true}]})]})]){
    const f=fixture();f.render(data);assert.match(f.root.textContent,/Список пока недоступен/);assert.equal(f.all().filter(item=>item.attrs.type==='checkbox').length,0);
  }
});

test('queries encode names and tags literally and cannot add URL parameters or paths',()=>{
  assert.equal(contactQuery({query:'@test &category=private',offset:30,category:'category_a'}),'/contacts?query=%40test+%26category%3Dprivate&offset=30&category=category_a');
  assert.equal(contactQuery({id:'person_a'}),'/contacts?id=person_a');
  assert.equal(contactQuery({query:'тест',offset:30,uncategorized:true}),'/contacts?query=%D1%82%D0%B5%D1%81%D1%82&offset=30&uncategorized=1');
  for(const args of [{uncategorized:1},{uncategorized:true,category:'category_a'},{uncategorized:true,id:'person_a'}])assert.throws(()=>contactQuery(args),/contacts_invalid/);
  for(const args of [{id:'../secret'},{offset:-1},{offset:5001},{query:'x'.repeat(101)},{category:'category&owner=2'}])assert.throws(()=>contactQuery(args),/contacts_invalid/);
});

test('visible selection is explicit, atomic at100, and retains offpage selections',()=>{
  const selection=new ContactSelection(['old_page']);selection.visible(['visible_a','visible_b'],true);
  assert.deepEqual(selection.values(),['old_page','visible_a','visible_b']);selection.visible(['visible_a'],false);assert.deepEqual(selection.values(),['old_page','visible_b']);
  const full=new ContactSelection(Array.from({length:99},(_,i)=>'contact_'+i));assert.equal(full.visible(['new_a','new_b'],true),false);assert.equal(full.ids.size,99);assert.equal(full.toggle('new_a',true),true);assert.equal(full.toggle('new_b',true),false);
  full.clear();assert.equal(full.ids.size,0);
});

test('membership payload is delta-only and cannot carry grants or unrelated recipients',()=>{
  assert.deepEqual(categoryMembersPayload('category_a',['person_b','person_a']),{id:'category_a',add_ids:['person_a','person_b'],remove_ids:[]});
  assert.deepEqual(categoryMembersPayload('category_a',['person_a'],true),{id:'category_a',add_ids:[],remove_ids:['person_a']});
  for(const ids of [[],['person_a','person_a'],['../other'],Array.from({length:101},(_,i)=>'p_'+i)])assert.throws(()=>categoryMembersPayload('category_a',ids),/contacts_invalid/);
});

test('search and page navigation preserve the selected IDs and never mutate membership',async()=>{
  const f=fixture();f.render(page({items:[person('a'),person('b')],total:31,next_offset:30}));await f.click('Выбрать показанных');assert.match(f.root.textContent,/Выбрано: 2 из 100/);
  await f.click('Следующие');assert.equal(f.loads[0].offset,30);f.render(page({items:[person('c')],offset:30,total:31}));
  const check=f.byLabel('Выбрать контакт Тестовый контакт');check.checked=true;await check.emit('change');assert.match(f.root.textContent,/Выбрано: 3 из 100/);
  const query=f.byLabel('Поиск контактов');query.value='@another';await f.click('Найти');assert.deepEqual(f.loads.at(-1),{query:'@another',category:'',offset:0});assert.equal(f.calls.length,0);assert.deepEqual(f.state.contactSelection.values(),['a','b','c']);
});

test('bulk assignment preserves selected IDs until acknowledgement then clears them',async()=>{
  const f=fixture();f.render(page());await f.click('Добавить выбранных');assert.equal(f.calls.length,0);
  await f.click('Выбрать показанных');const category=f.byLabel('Категория для выбранных контактов');category.value='category_a';await category.emit('change');await f.click('Добавить выбранных');
  assert.deepEqual(f.calls[0].payload,{id:'category_a',add_ids:['person_a'],remove_ids:[]});assert.equal(f.calls[0].revision,4);assert.equal(f.state.contactSelection.ids.size,1);
  await f.calls[0].options.onResult({message:'Saved'});assert.equal(f.state.contactSelection.ids.size,0);assert.equal(f.loads.length,1);
});

test('single contact assignment affects only that person and no privacy fields',async()=>{
  const f=fixture();f.render(page(),'person_a');await f.click('Добавить');assert.deepEqual(f.calls[0].payload,{id:'category_a',add_ids:['person_a'],remove_ids:[]});assert.equal(f.calls[0].action,'contact.category_members');
  f.render(page({items:[person('person_a',{category_ids:['category_a']})]}),'person_a');await f.click('Убрать');assert.deepEqual(f.calls[1].payload,{id:'category_a',add_ids:[],remove_ids:['person_a']});
});

test('unlinked owner label cannot create an access route and linking merge is explicit',async()=>{
  const f=fixture();f.render(page(),'person_a');assert.match(f.root.textContent,/Совпадение имени не даёт доступ/);assert.equal(f.all().some(item=>item.tag==='button'&&/Доступ к информации/.test(item.textContent)),false);
  f.setAccept(false);await f.click('Связать с Telegram');assert.equal(f.pickers.length,0);
  f.setAccept(true);await f.click('Связать с Telegram');assert.equal(f.pickers[0].id,'person_a');assert.match(f.confirmations.at(-1)[1],/карточки контакта объединятся/);assert.equal(f.calls.length,0);
});

test('same names remain separate until a server-confirmed canonical snapshot supplies one card',()=>{
  const f=fixture();const categories=[{id:'category_a',name:'Учёба',count:1},{id:'category_b',name:'Проект',count:1}];
  f.render(page({items:[person('phone_record',{category_ids:['category_a']}),person('telegram_record',{category_ids:['category_b'],link_state:'identified'})],total:2,categories}));
  assert.equal(f.all().filter(n=>n.attrs.class==='contact-row').length,2);assert.equal(f.calls.length,0);
  f.render(page({revision:5,items:[person('telegram_record',{category_ids:['category_a','category_b'],link_state:'identified'})],total:1,categories}));
  assert.equal(f.all().filter(n=>n.attrs.class==='contact-row').length,1);
  assert.match(f.root.textContent,/Учёба/);assert.match(f.root.textContent,/Проект/);assert.equal(f.calls.length,0);
});

test('confirmed-name merge conflicts stay visible without merging, granting or printing arbitrary diagnostics',()=>{
  const f=fixture();const data=page({items:[person('person_a',{merge_conflict:'confirmed_name'})]});
  f.render(data);assert.match(f.root.textContent,/Разные имена для обращения/);
  f.render(data,'person_a');assert.match(f.root.textContent,/Карточки пока сохранены отдельно/);assert.equal(f.calls.length,0);
  assert.equal(contactsReady(page({items:[person('person_a',{merge_conflict:'PRIVATE_DIAGNOSTIC'})]})),false);
});

test('contact sync describes only confirmed dated counts and never treats missing state as live success',()=>{
  const value={observed_at:1793268000,updated:3,linked:2,merged:1,ambiguous:1,conflicts:2,limited:3};
  const copy=contactSyncCopy(value);assert.match(copy.text,/МСК/);assert.match(copy.text,/объединено: 1/);
  assert.match(copy.warning,/Неоднозначных совпадений: 1/);assert.match(copy.warning,/Разных имён для обращения: 2/);assert.match(copy.warning,/предела списка: 3/);
  assert.equal(contactSyncCopy(null),null);assert.equal(contactSyncCopy({...value,observed_at:NaN}),null);assert.equal(contactSyncCopy({...value,limited:true}),null);
  const f=fixture();f.render(page());assert.doesNotMatch(f.root.textContent,/Контакты сверены/);
  f.render(page({contact_sync:value}));assert.match(f.root.textContent,/Контакты сверены/);assert.equal(f.calls.length,0);
});

test('multiple confirmed scopes have separate access routes and pending disclosure is explicit',async()=>{
  const f=fixture();f.render(page({items:[person('person_a',{link_state:'selected',privacy_recipients:[{id:'scope_a',label:'Аккаунт A',pending:true},{id:'scope_b',label:'Аккаунт B',pending:true}]})]}),'person_a');
  assert.match(f.root.textContent,/применятся, когда появится подключённый диалог/);await f.click('Настроить будущий доступ · Аккаунт A');await f.click('Настроить будущий доступ · Аккаунт B');assert.deepEqual(f.routes,['privacy/scope_a','privacy/scope_b']);assert.equal(f.calls.length,0);
  assert.match(contactStateCopy({link_state:'identified'}).label,/подтвердить/);
});

test('category create rename and delete retain normal action guards and clear grants nowhere',async()=>{
  const f=fixture();f.render(page());await f.click('Создать категорию');const name=f.byLabel('Название категории');name.value='Новая';await name.emit('input');assert.equal(f.state.dirty,true);await f.click('Сохранить категорию');assert.deepEqual(f.calls[0].payload,{name:'Новая',style:'auto',priority:0});
  await f.calls[0].options.onResult({});f.render(page());await f.click('Изменить');const renamed=f.byLabel('Название категории');renamed.value='Друзья';await renamed.emit('input');await f.click('Сохранить категорию');assert.deepEqual(f.calls[1].payload,{id:'category_a',name:'Друзья',style:'auto',priority:0});
  f.render(page());await f.click('Удалить');assert.deepEqual(f.calls[2].payload,{id:'category_a'});assert.match(f.calls[2].options.confirmation[1],/индивидуальные разрешения сохранятся/);
});

test('dirty category title is not silently discarded by a search',async()=>{
  const f=fixture();f.render(page());await f.click('Создать категорию');const name=f.byLabel('Название категории');name.value='Unsaved';await name.emit('input');f.setAccept(false);await f.click('Найти');assert.equal(f.loads.length,0);assert.equal(f.state.dirty,true);f.setAccept(true);await f.click('Найти');assert.equal(f.loads.length,1);
});

test('people and category views are visible controls; bulk actions appear above the list',async()=>{
  const f=fixture();f.render(page());
  const people=f.all().find(n=>n.attrs['data-contact-panel']==='people'),categories=f.all().find(n=>n.attrs['data-contact-panel']==='categories');
  assert.equal(people.hidden,false);assert.equal(categories.hidden,true);
  await f.click('Категории');assert.equal(people.hidden,true);assert.equal(categories.hidden,false);
  await f.click('Люди');assert.equal(people.hidden,false);
  const bulk=f.all().find(n=>n.attrs.class==='contact-bulk-toolbar');assert.equal(bulk.hidden,true);
  await f.click('Выбрать показанных');assert.equal(bulk.hidden,false);
  const nodes=f.all();assert.ok(nodes.indexOf(bulk)<nodes.findIndex(n=>n.attrs.class==='contact-list'));
  assert.ok(nodes.findIndex(n=>n.tag==='button'&&n.textContent==='Создать категорию')<nodes.findIndex(n=>n.attrs.class==='contact-list'));
});

test('category opens all members while preserving selection and resetting unrelated search',async()=>{
  const f=fixture();f.state.contactFilters={query:'Старый поиск',category:'',offset:30,uncategorized:true};
  f.render(page());await f.click('Выбрать показанных');await f.click('Категории');
  await f.byLabel('Люди в категории «Учебная группа»').emit('click');
  assert.deepEqual(f.loads.at(-1),{query:'',category:'category_a',offset:0});
  assert.equal(f.state.contactSection,'people');assert.deepEqual(f.state.contactSelection.values(),['person_a']);assert.equal(f.calls.length,0);
});

test('uncategorized filter survives search and pagination without pretending to filter one page',async()=>{
  const f=fixture();f.render(page({total:35,next_offset:30}));
  const filter=f.byLabel('Фильтр по категории');filter.value=':uncategorized';await filter.emit('change');
  assert.deepEqual(f.loads.at(-1),{query:'',category:'',offset:0,uncategorized:true});
  f.render(page({total:35,next_offset:30}));assert.equal(f.byLabel('Фильтр по категории').value,':uncategorized');
  await f.click('Следующие');assert.equal(f.loads.at(-1).offset,30);assert.equal(f.loads.at(-1).uncategorized,true);
  const query=f.byLabel('Поиск контактов');query.value='@new';await f.click('Найти');
  assert.deepEqual(f.loads.at(-1),{query:'@new',category:'',offset:0,uncategorized:true});
  filter.value='';assert.equal(f.calls.length,0);
});

test('selection summary stays visible in categories and impact includes people outside the page',async()=>{
  const f=fixture();f.render(page({items:[person('a'),person('b')]}));await f.click('Выбрать показанных');
  f.render(page({items:[person('c')],offset:30,total:31}));
  const check=f.byLabel('Выбрать контакт Тестовый контакт');check.checked=true;await check.emit('change');
  const bar=f.byLabel('Выбранные люди');assert.equal(bar.hidden,false);assert.match(bar.textContent,/Выбрано: 3 из 100/);
  assert.match(f.root.textContent,/На этой странице: 1\. На других страницах и вне поиска: 2/);
  const target=f.byLabel('Категория для выбранных контактов');target.value='category_a';await target.emit('change');
  assert.match(f.root.textContent,/«Учебная группа» · выбранных людей: 3/);
  assert.match(f.root.textContent,/сохранит другие категории/);assert.match(f.root.textContent,/только из этой категории/);
  await f.click('Категории');assert.equal(bar.hidden,false);
  await f.click('Изменить категории');assert.equal(f.state.contactSection,'people');
  await f.click('Убрать выбранных');assert.deepEqual(f.calls[0].payload,{id:'category_a',add_ids:[],remove_ids:['a','b','c']});
  await f.click('Снять весь выбор');assert.equal(bar.hidden,true);assert.equal(f.state.contactSelection.ids.size,0);
});

test('demo uncategorized filtering uses whole directory and remains accurate after membership change',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();
    await client.get('/contacts');
    const expected=client.contacts.filter(person=>person.category_ids.length===0).length;
    const page=await client.get('/contacts?uncategorized=1');assert.equal(page.total,expected);assert.ok(page.items.every(person=>person.category_ids.length===0));
    const selected=page.items[0];await client.action('contact.category_members',{id:'demo_category_students',add_ids:[selected.id],remove_ids:[]},page.revision);
    const after=await client.get('/contacts?uncategorized=1');assert.equal(after.total,expected-1);assert.ok(!after.items.some(person=>person.id===selected.id));
    await assert.rejects(client.get('/contacts?uncategorized=1&category=demo_category_students'),error=>error.code==='invalid_request');
  }finally{globalThis.location=previous;}
});

test('live search debounces and does not submit dirty edits or stale screens',async t=>{
  t.mock.timers.enable({apis:['setTimeout']});
  const f=fixture();f.render(page());const query=f.byLabel('Поиск контактов');
  query.value='И';await query.emit('input');t.mock.timers.tick(200);assert.equal(f.loads.length,0);
  query.value='Иван';await query.emit('input');t.mock.timers.tick(299);assert.equal(f.loads.length,0);
  t.mock.timers.tick(1);await Promise.resolve();assert.deepEqual(f.loads,[{query:'Иван',category:'',offset:0}]);assert.equal(f.calls.length,0);
  f.state.dirty=true;query.value='Пётр';await query.emit('input');t.mock.timers.tick(300);await Promise.resolve();assert.equal(f.loads.length,1);assert.equal(f.confirmations.length,0);
  f.state.dirty=false;await query.emit('input');f.render(page(),'person_a');t.mock.timers.tick(300);await Promise.resolve();assert.equal(f.loads.length,1);
});

test('create and assign uses new opaque category id and fresh revision after acknowledged creation',async()=>{
  const f=fixture(),actions=[],notices=[];f.ui.notify=text=>notices.push(text);
  f.state.client={get:async path=>{assert.equal(path,'/contacts?offset=0');return page({revision:5,categories:[{id:'category_a',name:'Учебная группа',count:2},{id:'category_new',name:'Семинар',count:0}]});},action:async(...args)=>{actions.push(args);return {message:'Saved'};}};
  f.render(page({items:[person('a'),person('b')]}));await f.click('Выбрать показанных');await f.click('Новая категория для выбранных');
  const name=f.byLabel('Название категории');name.value='Семинар';await name.emit('input');await f.click('Создать и добавить выбранных');
  assert.equal(f.calls[0].action,'contact.category_save');assert.equal(f.calls[0].revision,4);assert.equal(actions.length,0);assert.equal(f.state.contactSelection.ids.size,2);
  name.value='Изменено после отправки';await f.calls[0].options.onResult({message:'Created'});
  assert.deepEqual(actions,[['contact.category_members',{id:'category_new',add_ids:['a','b'],remove_ids:[]},5]]);
  assert.equal(f.state.contactSelection.ids.size,0);assert.match(notices.at(-1),/Добавлено людей: 2/);
});

for(const change of ['none','generation','renderTicket','route'])test('live search restores cursor only to its returned render: '+change,async t=>{
  t.mock.timers.enable({apis:['setTimeout']});
  const f=fixture(),previousDocument=globalThis.document;let focused=0,range=null;
  f.state.generation=1;f.state.authenticated=true;f.state.route='contacts';f.render(page());
  const query=f.byLabel('Поиск контактов');query.value='Тест';query.selectionStart=2;
  globalThis.document={activeElement:query};
  f.ui.reloadContacts=async()=>{
    f.state.generation=2;f.render(page());
    const refreshed=f.byLabel('Поиск контактов');refreshed.focus=()=>{focused++;};refreshed.setSelectionRange=(...args)=>{range=args;};
    f.root.querySelector=()=>refreshed;
    const marker={generation:f.state.generation,renderTicket:f.state.contactRenderTicket,route:'contacts'};
    if(change==='generation')f.state.generation++;
    if(change==='renderTicket')f.state.contactRenderTicket++;
    if(change==='route')f.state.route='assistant';
    return marker;
  };
  try{
    await query.emit('input');t.mock.timers.tick(300);await new Promise(resolve=>setImmediate(resolve));
    assert.equal(focused,change==='none'?1:0);assert.deepEqual(range,change==='none'?[2,2]:null);
  }finally{globalThis.document=previousDocument;}
});

test('create and assign preserves selection on partial failure and never retries membership',async()=>{
  const f=fixture(),actions=[],notices=[];f.ui.notify=text=>notices.push(text);
  f.state.client={get:async()=>page({revision:5,categories:[{id:'category_a',name:'Учебная группа',count:2},{id:'category_new',name:'Семинар',count:0}]}),action:async(...args)=>{actions.push(args);throw Error('response lost');}};
  f.render(page());await f.click('Выбрать показанных');await f.click('Новая категория для выбранных');const name=f.byLabel('Название категории');name.value='Семинар';await name.emit('input');await f.click('Создать и добавить выбранных');await f.calls[0].options.onResult({message:'Created'});
  assert.equal(actions.length,1);assert.deepEqual(f.state.contactSelection.values(),['person_a']);assert.match(notices.at(-1),/Категория создана, но добавление людей не подтверждено/);assert.equal(f.loads.length,1);
});

test('create and assign stops when navigation changes during readback',async()=>{
  const f=fixture();let finish;let assignments=0;
  f.state.client={get:()=>new Promise(resolve=>{finish=resolve;}),action:async()=>{assignments++;return {};}};
  f.render(page());await f.click('Выбрать показанных');await f.click('Новая категория для выбранных');const name=f.byLabel('Название категории');name.value='Семинар';await name.emit('input');await f.click('Создать и добавить выбранных');
  const pending=f.calls[0].options.onResult({message:'Created'});f.state.generation=2;
  finish(page({revision:5,categories:[{id:'category_new',name:'Семинар',count:0}]}));await pending;assert.equal(assignments,0);assert.equal(f.state.contactSelection.ids.size,1);
});
test('demo category rule and adaptation state persist while academic sync stays explicitly unavailable',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();
    let page=await client.get('/contacts');
    await client.action('contact.category_save',{id:'demo_category_personal',name:'Личный круг',style:'formal',priority:900},page.revision);
    page=await client.get('/contacts');assert.equal(page.categories[0].style,'formal');assert.equal(page.categories[0].priority,900);
    let person=await client.get('/personalization?id=demo_elena');assert.equal(person.policy.category_style,'formal');
    await client.action('personalization.adaptation',{id:'demo_elena',enabled:false},person.revision);
    person=await client.get('/personalization?id=demo_elena');assert.equal(person.adaptation.enabled,false);
    await client.action('personalization.adaptation_rollback',{id:'demo_elena',version:1},person.revision);
    const academic=await client.get('/academic');assert.equal(academic.available,false);assert.equal(academic.enabled,false);assert.deepEqual(academic.sources,[]);assert.match(academic.message,/сбор и пересылка выключены/);
  }finally{globalThis.location=previous;}
});

test('module stays inert with respect to network, browser storage, HTML and identity matching',async()=>{
  const source=await readFile(new URL('./contacts.mjs',import.meta.url),'utf8');
  for(const pattern of [/innerHTML/,/localStorage/,/sessionStorage/,/\bfetch\(/,/\beval\(/,/phone_number/,/\.find\([^\n]*name\s*===/])assert.doesNotMatch(source,pattern);
  const f=fixture();f.render(page({items:[person('person_a',{name:'<img src=x onerror=alert(1)>'})]}));assert.match(f.root.textContent,/<img src=x/);assert.equal(f.all().some(item=>item.tag==='img'),false);
});


test('confirmed name editor saves owner text and clear never adopts private label',async()=>{
 const f=fixture();f.render(page({items:[person('person_a',{name:'Иван',confirmed_name:'Иван',private_label:'My private label'})]}),'person_a');
 const input=f.byLabel('Имя для обращения');assert.equal(input.value,'Иван');
 assert.match(f.root.textContent,/Запись в вашей телефонной книге сама по себе не передаётся ИИ/);
 input.value='Александр';await input.emit('input');await f.click('Сохранить имя');
 assert.deepEqual(f.calls[0].payload,{id:'person_a',name:'Александр'});assert.equal(f.calls[0].revision,4);
 await f.click('Не использовать имя');assert.deepEqual(f.calls[1].payload,{id:'person_a',name:''});
 input.value='Иван\u202e';await input.emit('input');await f.click('Сохранить имя');assert.equal(f.calls.length,2);
});

test('real demo dispatch saves searches and clears confirmed names without losing alias or categories',async()=>{
 const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
 try{
  const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();
  let data=await client.get('/contacts?id=contact_demo_elena');
  const before=data.items[0],categories=[...before.category_ids];
  await client.action('contact.name_save',{id:before.id,name:'Лена'},data.revision);
  data=await client.get('/contacts?query='+encodeURIComponent('Лена'));
  assert.equal(data.items[0].confirmed_name,'Лена');assert.equal(data.items[0].private_label,'Елена Смирнова');
  data=await client.get('/contacts?query='+encodeURIComponent('@elena_demo'));assert.equal(data.items[0].id,before.id);
  await client.action('contact.name_save',{id:before.id,name:''},data.revision);
  data=await client.get('/contacts?id='+before.id);assert.equal(data.items[0].confirmed_name,'');
  assert.equal(data.items[0].name,'Елена Смирнова');assert.deepEqual(data.items[0].category_ids,categories);
 }finally{globalThis.location=previous;}
});

test('demo voice selection preserves reply pause, permissions and pending drafts',async()=>{
 const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
 try{
  const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();
  const data=await client.get('/contacts?id=contact_demo_elena'),person=data.items[0];
  const before=JSON.stringify({enabled:client.settings.enabled,privacy:client.privacy,drafts:client.replyDrafts});
  await client.action('contact.voice_reply',{id:person.id,enabled:true,voice_revision:0},data.revision);
  assert.equal(JSON.stringify({enabled:client.settings.enabled,privacy:client.privacy,drafts:client.replyDrafts}),before);
  const after=await client.get('/contacts?id='+person.id);assert.equal(after.items[0].voice_reply.enabled,true);
  await assert.rejects(client.action('contact.voice_reply',{id:person.id,enabled:false,voice_revision:0},after.revision));
 }finally{globalThis.location=previous;}
});
