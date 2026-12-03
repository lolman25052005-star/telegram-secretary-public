/* Owner-only contact presentation. No provider calls, identity matching or grants. */
const MAX_SELECTION=100;
const UNCATEGORIZED=':uncategorized';
export const contactId=value=>typeof value==='string'&&/^[A-Za-z0-9_-]{1,256}$/.test(value);
const list=value=>Array.isArray(value)?value:[];
const integer=value=>Number.isSafeInteger(value)&&value>=0;
const text=(value,max)=>typeof value==='string'&&value.length<=max&&!value.includes('\0');
const LINK_STATES=new Set(['unlinked','identified','selected','bound']);

export function contactsReady(data){
  return data?.available!==false&&integer(data?.revision)&&integer(data.total)&&data.total<=5000&&
    integer(data.offset)&&data.offset<=5000&&data.limit===30&&
    (data.next_offset===null||integer(data.next_offset)&&data.next_offset>data.offset&&data.next_offset<5000)&&
    Array.isArray(data.items)&&data.items.length<=30&&new Set(data.items.map(item=>item.id)).size===data.items.length&&
    data.items.every(item=>contactId(item.id)&&text(item.name,200)&&(!item.username||text(item.username,100))&&
      LINK_STATES.has(item.link_state)&&[undefined,'','confirmed_name'].includes(item.merge_conflict)&&Array.isArray(item.category_ids)&&item.category_ids.every(contactId)&&
      (!item.dialog_id||contactId(item.dialog_id))&&(!['unlinked','identified'].includes(item.link_state)||!list(item.privacy_recipients).length)&&list(item.privacy_recipients).every(scope=>contactId(scope.id)&&text(scope.label,200)&&typeof scope.pending==='boolean'))&&
    Array.isArray(data.categories)&&data.categories.length<=100&&new Set(data.categories.map(item=>item.id)).size===data.categories.length&&
    data.categories.every(item=>contactId(item.id)&&text(item.name,80)&&item.name.trim()&&integer(item.count));
}

export function contactQuery({query='',offset=0,category='',id='',uncategorized=false}={}){
  if(!text(query,100)||!integer(offset)||offset>5000||category&&!contactId(category)||id&&!contactId(id)||typeof uncategorized!=='boolean'||uncategorized&&(category||id))throw Error('contacts_invalid');
  const result=new URLSearchParams();
  if(id)result.set('id',id);
  else{if(query.trim())result.set('query',query.trim());result.set('offset',String(offset));if(category)result.set('category',category);if(uncategorized)result.set('uncategorized','1');}
  return '/contacts?'+result.toString();
}

export function contactStateCopy(item){
  if(item.link_state==='bound')return {label:'Диалог подключён',text:'Личные сведения разрешаются отдельно в настройках доступа.'};
  if(item.link_state==='selected')return {label:'Выбран в Telegram',text:'Назначенные вами разрешения применятся, когда появится подключённый диалог.'};
  if(item.link_state==='identified')return {label:'Нужно подтвердить в Telegram',text:'Аккаунт определён. Подтвердите точного человека через кнопку выбора в Telegram.'};
  return {label:'Нужно связать с Telegram',text:'Контакт из адресной книги пока не связан с аккаунтом. Совпадение имени не даёт доступ к сведениям.'};
}

export function contactSyncCopy(value){
  if(!value||typeof value.observed_at!=='number'||!Number.isFinite(value.observed_at)||value.observed_at<=0||value.observed_at>=8640000000000||
    !['updated','linked','merged','ambiguous','conflicts','limited'].every(key=>integer(value[key])&&value[key]<=5000))return null;
  const date=new Intl.DateTimeFormat('ru-RU',{timeZone:'Europe/Moscow',day:'numeric',month:'long',hour:'2-digit',minute:'2-digit'}).format(new Date(value.observed_at*1000));
  const issues=[];
  if(value.ambiguous)issues.push('Неоднозначных совпадений: '+value.ambiguous+'. Их нужно проверить вручную.');
  if(value.conflicts)issues.push('Разных имён для обращения: '+value.conflicts+'. Карточки сохранены отдельно.');
  if(value.limited)issues.push('Не добавлено из-за предела списка: '+value.limited+'.');
  return {text:`Контакты сверены ${date} МСК. Обновлено: ${value.updated} · связано: ${value.linked} · объединено: ${value.merged}.`,warning:issues.join(' ')};
}

export class ContactSelection{
  constructor(ids=[]){this.ids=new Set(list(ids).filter(contactId).slice(0,MAX_SELECTION));}
  toggle(id,enabled){
    if(!contactId(id))return false;
    if(enabled&&!this.ids.has(id)&&this.ids.size>=MAX_SELECTION)return false;
    enabled?this.ids.add(id):this.ids.delete(id);return true;
  }
  visible(ids,enabled){
    const valid=[...new Set(ids.filter(contactId))];
    if(enabled&&new Set([...this.ids,...valid]).size>MAX_SELECTION)return false;
    valid.forEach(id=>this.toggle(id,enabled));return true;
  }
  values(){return [...this.ids].sort();}
  clear(){this.ids.clear();}
}

export function categoryMembersPayload(category,ids,remove=false){
  if(!contactId(category)||!Array.isArray(ids)||!ids.length||ids.length>MAX_SELECTION||ids.some(id=>!contactId(id))||new Set(ids).size!==ids.length)throw Error('contacts_invalid');
  return {id:category,add_ids:remove?[]:[...ids].sort(),remove_ids:remove?[...ids].sort():[]};
}

// A bounded recipient browser shared by archive import, files and style pages.
// Selected people survive a search; loading another page never changes grants.
export function createDialogBrowser(ui,{initialPage={},selectedIds=[],multiple=false,onChange=()=>{},onOpen=null}={}){
  const {el,button,field,notice}=ui,selected=new Set(selectedIds),known=new Map();
  let page=initialPage,ticket=0;
  const host=el('div'),results=el('div'),pager=el('div',{class:'form-actions'}),status=el('p',{'aria-live':'polite'});
  const query=el('input',{type:'search',maxlength:100,placeholder:'Имя или @тег','aria-label':'Поиск диалогов для выбора'});
  const current=()=>ui.isCurrent?.()!==false;
  function show(value){
    if(!current())return;page=value;
    const people=list(page.recipients);people.forEach(person=>known.set(person.id,person));
    results.replaceChildren(...people.map(person=>{
      const label=(person.name||'Собеседник')+(person.username?' · @'+person.username.replace(/^@/,''):'');
      if(onOpen)return button(label,()=>onOpen(person),'quiet full');
      const input=el('input',{type:multiple?'checkbox':'radio',name:'recipient-picker',checked:selected.has(person.id),disabled:person.excluded&&!multiple,
        'aria-label':'Выбрать '+label,onChange:()=>{if(!current())return;if(!multiple)selected.clear();input.checked?selected.add(person.id):selected.delete(person.id);onChange([...selected],known);show(page);}});
      return el('label',{class:'recipient-choice'},input,el('span',{},label));
    }));
    if(!people.length)results.append(notice('Никого не найдено. Попробуйте другое имя или @тег.'));
    status.textContent='Найдено: '+(page.total??people.length)+(onOpen?'':' · выбрано: '+selected.size);
    pager.replaceChildren(button('Предыдущие люди',()=>load(Math.max(0,(page.offset||0)-20)),'quiet',{disabled:!(page.offset>0)}),button('Следующие люди',()=>load(page.next_offset),'quiet',{disabled:!Number.isInteger(page.next_offset)}));
  }
  async function load(offset=0){
    const attempt=++ticket;
    try{const data=await ui.loadPage({query:query.value.trim(),offset});if(current()&&attempt===ticket)show(data);}
    catch{if(current()&&attempt===ticket)results.replaceChildren(notice('Не удалось обновить список. Выбор сохранён.','warn'));}
  }
  query.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();load();}});
  host.append(el('div',{class:'contact-search'},field('Найти человека',query),button('Найти человека',()=>load(),'secondary')),status,results,pager);
  show(initialPage);
  return {node:host,values:()=>[...selected],selected:()=>known.get([...selected][0]),clear:()=>{selected.clear();show(page);},load};
}

export function privacyQuery({query='',offset=0,id='',connection='',factOffset=0}={}){
  if(!text(query,100)||!integer(offset)||offset>5000||!integer(factOffset)||factOffset>5000||id&&!contactId(id)||connection&&!contactId(connection))throw Error('contacts_invalid');
  const params=new URLSearchParams();
  if(id)params.set('id',id);
  else{params.set('offset',String(offset));if(query.trim())params.set('query',query.trim());if(connection)params.set('connection',connection);if(factOffset)params.set('fact_offset',String(factOffset));}
  return '/privacy?'+params.toString();
}

// The full grant set is retained in memory independently of search results.
// A search never changes permissions and an old response cannot replace a new one.
export function createRecipientPicker(ui,{selectedIds=[],selectedRecipients=[],connectionId='',initialPage=null,onChange=()=>{},isCurrent=()=>true}={}){
  const {el,button,field,notice}=ui,selection=new ContactSelection(selectedIds),known=new Map();
  let ticket=0,disposed=false,page=null;
  const accept=person=>person&&contactId(person.id)&&(!connectionId||person.connection_id===connectionId);
  list(selectedRecipients).filter(accept).forEach(person=>known.set(person.id,person));
  const host=el('div',{class:'recipient-choices'}),chips=el('div',{class:'contact-selected-list'}),results=el('div'),status=el('p',{class:'field-hint','aria-live':'polite'}),pager=el('div',{class:'form-actions'});
  const query=el('input',{type:'search',maxlength:100,placeholder:'Имя или @тег','aria-label':'Поиск получателей факта',autocomplete:'off'});
  const current=()=>!disposed&&isCurrent();
  function selectedView(){
    chips.replaceChildren(...selection.values().map(id=>{
      const person=known.get(id),label=person?.name||person?.username||'Выбранный аккаунт';
      return button(label+(person?.pending?' · ожидает диалога':'')+' ×',()=>{if(!current())return;selection.toggle(id,false);onChange();selectedView();if(page)show(page);},'quiet small',{'aria-label':'Убрать получателя '+label});
    }));status.textContent='Выбрано: '+selection.ids.size+' из 100. Поиск сохраняет уже выбранных людей.';
  }
  function show(data){
    if(!current())return;
    page=data;
    const people=list(data.recipients).filter(accept);people.forEach(person=>known.set(person.id,person));
    results.replaceChildren(...people.map(person=>{
      const box=el('input',{type:'checkbox',checked:selection.ids.has(person.id),'aria-label':'Разрешить факт: '+(person.name||person.username||'Собеседник'),onChange:()=>{
        if(!current())return;
        if(!selection.toggle(person.id,box.checked))ui.notify?.('Для личного факта можно выбрать до 100 человек.');
        box.checked=selection.ids.has(person.id);onChange();selectedView();
      }});
      return el('label',{class:'recipient-choice'},box,el('span',{},el('strong',{},person.name||person.username||'Собеседник'),person.username&&el('small',{class:'field-hint'},'@'+person.username.replace(/^@/,'')),person.pending&&el('small',{class:'field-hint'},'Применится, когда появится подключённый диалог')));
    }));
    if(!people.length)results.append(notice('Никого не найдено. Добавьте точного человека из Telegram в разделе «Люди и категории».'));
    const offset=Number.isInteger(data.offset)?data.offset:0,next=Number.isInteger(data.next_offset)?data.next_offset:null;
    pager.replaceChildren(button('Предыдущие получатели',()=>load(Math.max(0,offset-30)),'quiet',{disabled:offset===0}),button('Следующие получатели',()=>load(next),'quiet',{disabled:next===null}));selectedView();
  }
  async function load(offset=0){
    if(!current()||!integer(offset)||offset>5000)return;
    const attempt=++ticket;results.setAttribute('aria-busy','true');
    try{
      const data=await ui.loadPage({query:query.value.trim(),offset,connection:connectionId});
      if(!current()||attempt!==ticket)return;
      if(!Array.isArray(data?.recipients))throw Error('invalid_response');show(data);
    }catch(error){if(current()&&attempt===ticket)results.replaceChildren(notice('Не удалось обновить поиск. Ранее выбранные люди сохранены.','warn'));}
    finally{if(current()&&attempt===ticket)results.setAttribute('aria-busy','false');}
  }
  query.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();load();}});
  host.append(notice('Разрешение выдаётся конкретному аккаунту. Категория и похожее имя сами по себе не открывают доступ.'),status,chips,el('div',{class:'contact-search'},field('Найти получателя',query),button('Найти получателя',()=>load(),'secondary')),results,pager);
  if(initialPage)show(initialPage);else{selectedView();void load();}
  return {node:host,values:()=>selection.values(),dispose(){disposed=true;ticket++;known.clear();selection.clear();},load};
}

export function createContactViews(ui){
  const {el,card,intro,notice,button,linkButton,field,actionButton,replace,root,state}=ui;
  const styleCopy=value=>({auto:'По смыслу',friendly:'Дружелюбная',business:'Деловая',formal:'Официальная',organizer:'Организаторская'}[value]||'По смыслу');
  const selection=()=>{
    if(!(state.contactSelection instanceof ContactSelection))state.contactSelection=new ContactSelection();
    return state.contactSelection;
  };
  const saved=async(result,{clear=false}={})=>{
    if(clear)selection().clear();state.dirty=false;
    ui.notify?.(result?.message||'Сохранено');await ui.reloadContacts(state.contactFilters||{});
  };
  const scopes=person=>list(person.privacy_recipients).filter(scope=>contactId(scope.id));
  const pick=async person=>{
    if(person?.link_state==='unlinked'&&!await ui.confirm('Связать контакт с Telegram?',
      'Если этот аккаунт уже добавлен, карточки контакта объединятся. Категории сохранятся; новые разрешения на личные сведения не появятся.','Выбрать аккаунт'))return;
    await ui.openContactPicker?.(person||null);
  };
  const identity=person=>el('div',{class:'row-content'},el('strong',{class:'row-title'},person.name||'Контакт без имени'),
    person.book_excluded&&el('span',{class:'field-hint'},'Исключён из адресной книги. Доступ можно изменить в карточке.'),
    person.username&&el('span',{class:'field-hint'},'@'+person.username.replace(/^@/,'')),
    el('span',{class:'field-hint'},contactStateCopy(person).label),
    person.merge_conflict==='confirmed_name'&&el('span',{class:'pill amber'},'Разные имена для обращения'));

  function renderContacts(data,id=''){
    clearTimeout(state.contactSearchTimer);delete state.contactSearchTimer;
    const renderTicket=(state.contactRenderTicket||0)+1,generation=state.generation;
    state.contactRenderTicket=renderTicket;
    const active=()=>state.contactRenderTicket===renderTicket&&state.generation===generation&&state.authenticated!==false;
    if(!contactsReady(data)){replace(root,intro('Люди и категории',''),card('Список пока недоступен','◯',notice('Обновите экран. Контакты, категории и разрешения не изменены.')),linkButton('К приватности','privacy','quiet'));return;}
    const selected=selection(),categories=data.categories;
    state.contactsRevision=data.revision;
    if(id){
      const person=data.items.find(item=>item.id===id);
      if(!person){replace(root,intro('Контакт не найден','Обновите список людей.'),linkButton('К людям','contacts','secondary'));return;}
      const status=contactStateCopy(person),existing=new Set(person.category_ids);
      const options=categories.map(category=>{
        const present=existing.has(category.id);
        return el('div',{class:'contact-category-row'},el('div',{class:'row-content'},el('strong',{},category.name),el('span',{class:'field-hint'},present?'В этой категории':'Не добавлен')),
          actionButton(present?'Убрать':'Добавить','contact.category_members',categoryMembersPayload(category.id,[person.id],present),data.revision,{onResult:result=>saved(result)},present?'quiet':'secondary'));
      });
      const access=scopes(person);
      const name=el('input',{value:person.confirmed_name||'',maxlength:80,autocomplete:'off','aria-label':'Имя для обращения',placeholder:'Например, Иван Петрович Соколов'});
      const saveName=actionButton('Сохранить имя','contact.name_save',()=>({id:person.id,name:name.value.trim()}),data.revision,{onResult:result=>saved(result)});
      const clearName=actionButton('Не использовать имя','contact.name_save',{id:person.id,name:''},data.revision,{onResult:result=>saved(result)},'quiet');
      clearName.disabled=!person.confirmed_name;
      name.addEventListener('input',()=>{state.dirty=true;saveName.disabled=name.value.length>80||/[\p{Cc}\p{Cf}\p{Cs}]/u.test(name.value);});
      const voice=person.voice_reply;
      let voiceCard=null;
      if(voice&&typeof voice.enabled==='boolean'&&integer(voice.revision)){
        const format=el('select',{'aria-label':'Формат ответа'},
          el('option',{value:'text',selected:!voice.enabled},'Текстом'),
          el('option',{value:'voice',selected:voice.enabled},'Короткие ответы голосом'));
        format.addEventListener('change',()=>{state.dirty=true;});
        voiceCard=card('Ответы этому человеку','◉',[
          field('Формат ответа',format),
          notice('Синтетический голос с подписью ИИ. Длинные ответы и согласования — текстом.'),
          voice.available!==true&&notice('Озвучка пока выключена на сервере. Выбранный формат сохранится.','warn'),
          actionButton('Сохранить формат','contact.voice_reply',()=>({id:person.id,enabled:format.value==='voice',voice_revision:voice.revision}),data.revision,{onResult:result=>saved(result)})]);
      }
      replace(root,intro(person.name||'Контакт',person.username?'@'+person.username.replace(/^@/,''):'Личная карточка контакта.','ЛЮДИ'),
        card('Как обращаться к человеку','◯',[field('Имя или ФИО для обращения',name,'Укажите подтверждённое имя или ФИО. Для неизменной формы: «Только: Анна Сергеевна». До 80 символов.'),notice('Из полного ФИО помощник выберет имя или имя и отчество по ситуации, если они определены однозначно. Короткое обращение сохранится. Имя не повторяется в каждом ответе. Пустое поле отключает обращение по имени. Запись в вашей телефонной книге сама по себе не передаётся ИИ.'),person.private_label&&notice('В вашей книге: '+person.private_label),el('div',{class:'form-actions'},saveName,clearName)]),
        (person.private_role||person.private_relationship)&&card('Моя заметка о контакте','◯',[
          person.private_role&&el('p',{},person.private_role),person.private_relationship&&el('p',{},person.private_relationship)]),
        card('Связь с Telegram','◯',[notice(status.text),
          person.merge_conflict==='confirmed_name'&&notice('Разные имена для обращения — проверьте перед объединением. Карточки пока сохранены отдельно. Уточните имя в обеих карточках и снова свяжите нужного человека через Telegram.','warn'),
          !access.length&&button(['unlinked','identified'].includes(person.link_state)?'Связать с Telegram':'Выбрать человека в Telegram',()=>pick(person),'secondary'),
          access.map(scope=>linkButton((scope.pending?'Настроить будущий доступ · ':'Доступ к информации · ')+scope.label,'privacy/'+encodeURIComponent(scope.id),'secondary full')),
          person.link_state==='bound'&&person.dialog_id&&linkButton('Открыть диалог','dialogs/'+encodeURIComponent(person.dialog_id),'quiet')]),
        voiceCard,card('Категории','◫',[notice('Категория задаёт общую манеру ответа и назначенный ей доступ к учебным чатам. Индивидуальная манера важнее. Личные сведения разрешаются отдельно.'),options.length?options:notice('Категорий пока нет. Создайте их в общем списке людей.')]),
        linkButton('Все люди и категории','contacts','secondary'));
      return;
    }
    const current=state.contactFilters||{query:'',category:'',offset:0};
    const editor=el('div'),message=el('div',{'aria-live':'polite'});
    const query=el('input',{type:'search',maxlength:100,value:current.query||'',placeholder:'Имя или @тег','aria-label':'Поиск контактов',autocomplete:'off'});
    const filter=el('select',{'aria-label':'Фильтр по категории'},el('option',{value:'',selected:!current.category&&!current.uncategorized},'Все люди'),el('option',{value:UNCATEGORIZED,selected:current.uncategorized===true},'Без категории'),categories.map(category=>el('option',{value:category.id,selected:category.id===current.category},category.name+' · '+category.count)));
    const load=async({offset=0,automatic=false,filterValue=filter.value,resetQuery=false,showPeople=false}={})=>{
      clearTimeout(state.contactSearchTimer);delete state.contactSearchTimer;
      if(!active()||automatic&&(state.dirty||state.mutating))return;
      if(state.dirty&&!await ui.confirm('Перейти к списку?','Несохранённое название категории будет потеряно.','Перейти'))return;
      if(!active())return;
      const restoreFocus=automatic&&typeof document!=='undefined'&&document.activeElement===query;
      const position=query.selectionStart;
      state.dirty=false;state.contactFilters={query:resetQuery?'':query.value.trim(),category:filterValue===UNCATEGORIZED?'':filterValue,offset,...(filterValue===UNCATEGORIZED?{uncategorized:true}:{})};
      if(showPeople)state.contactSection='people';
      const restored=await ui.reloadContacts(state.contactFilters);
      if(!restored||restored.generation!==state.generation||restored.renderTicket!==state.contactRenderTicket||restored.route!=='contacts'||restored.route!==state.route||state.authenticated===false)return;
      const refreshed=root.querySelector?.('[aria-label="Поиск контактов"]');
      if(restoreFocus&&refreshed?.value===query.value.trim()){
        refreshed.focus();if(Number.isInteger(position))refreshed.setSelectionRange?.(position,position);
      }else if(showPeople||offset!==data.offset||filterValue!==(current.uncategorized?UNCATEGORIZED:current.category||'')){
        root.querySelector?.('[data-contact-panel="people"]')?.scrollIntoView?.({behavior:'smooth',block:'start'});
      }
    };
    query.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();load();}});
    query.addEventListener('input',()=>{
      clearTimeout(state.contactSearchTimer);
      state.contactSearchTimer=setTimeout(()=>{if(active())void load({automatic:true}).catch(()=>{if(active())ui.notify?.('Не удалось обновить поиск. Выбор людей сохранён.');});},300);
    });
    filter.addEventListener('change',()=>load());
    const target=el('select',{'aria-label':'Категория для выбранных контактов'},el('option',{value:'',selected:true},'Выберите категорию'),categories.map(category=>el('option',{value:category.id},category.name)));
    const count=el('p',{class:'contact-selection-count'}),checks=[],bulk=el('div',{class:'contact-bulk-toolbar'});
    const selectionTotal=el('strong',{'aria-live':'polite'}),impact=el('div',{class:'contact-membership-preview','aria-live':'polite'});
    const selectionBar=el('div',{class:'contact-selection-bar',role:'region','aria-label':'Выбранные люди'},selectionTotal,
      button('Изменить категории',()=>{showSection('people');bulk.scrollIntoView?.({behavior:'smooth',block:'center'});target.focus?.();},'secondary'));
    const added=actionButton('Добавить выбранных','contact.category_members',()=>categoryMembersPayload(target.value,selected.values()),data.revision,{onResult:result=>saved(result,{clear:true})});
    const removed=actionButton('Убрать выбранных','contact.category_members',()=>categoryMembersPayload(target.value,selected.values(),true),data.revision,{onResult:result=>saved(result,{clear:true})},'quiet');
    const refresh=()=>{
      const total=selected.ids.size,visible=data.items.filter(person=>selected.ids.has(person.id)).length,offpage=total-visible,category=categories.find(item=>item.id===target.value);
      selectionTotal.textContent='Выбрано: '+total+' из '+MAX_SELECTION;
      count.textContent='На этой странице: '+visible+'. На других страницах и вне поиска: '+offpage+'. Действие применяется ко всем выбранным.';
      selectionBar.hidden=bulk.hidden=!total;added.disabled=removed.disabled=!total||!category;
      replace(impact,category?el('div',{},el('strong',{},'«'+category.name+'» · выбранных людей: '+total),
        el('p',{},'«Добавить» сохранит другие категории и не создаст повторное членство. «Убрать» исключит людей только из этой категории.'),
        el('p',{class:'field-hint'},'Манера категории: '+styleCopy(category.style)+'. Индивидуальная манера человека важнее. Членство также влияет на учебный доступ, если он выдан этой категории. Личные сведения разрешаются отдельно.')):
        el('p',{},'Выберите категорию. Состав остальных категорий сохранится.'));
      checks.forEach(([id,box])=>{box.checked=selected.ids.has(id);});
    };
    target.addEventListener('change',refresh);
    const people=data.items.map(person=>{
      const check=el('input',{type:'checkbox',checked:selected.ids.has(person.id),'aria-label':'Выбрать контакт '+(person.name||'без имени'),onChange:()=>{
        if(!selected.toggle(person.id,check.checked))replace(message,notice('За один раз можно выбрать до '+MAX_SELECTION+' человек.','warn'));refresh();
      }});checks.push([person.id,check]);
      return el('li',{class:'contact-row'},el('label',{class:'contact-pick'},check,el('span',{class:'contact-sr-only'},'Выбрать')),
        button(identity(person),()=>ui.navigate('contacts/'+encodeURIComponent(person.id)),'quiet contact-open'),
        el('div',{class:'contact-tags'},categories.filter(category=>person.category_ids.includes(category.id)).map(category=>el('span',{class:'pill'},category.name))));
    });
    function editCategory(category=null,assignSelected=false){
      const show=async()=>{
        if(state.dirty&&!await ui.confirm('Открыть другую категорию?','Несохранённое название будет потеряно.','Открыть'))return;
        state.dirty=false;
        const name=el('input',{value:category?.name||'',maxlength:80,'aria-label':'Название категории',placeholder:'Например, Учебная группа'});
        const style=el('select',{'aria-label':'Манера категории'},[['auto','По смыслу разговора'],['friendly','Дружелюбная'],['business','Деловая'],['formal','Официальная'],['organizer','Организаторская']].map(([value,label])=>el('option',{value,selected:(category?.style||'auto')===value},label)));
        const priority=el('input',{type:'number',min:0,max:1000,step:1,value:category?.priority||0,'aria-label':'Приоритет категории'});
        name.addEventListener('input',()=>{state.dirty=true;save.disabled=!name.value.trim();});
        style.addEventListener('change',()=>{state.dirty=true;});priority.addEventListener('input',()=>{state.dirty=true;save.disabled=!name.value.trim()||!Number.isInteger(Number(priority.value))||Number(priority.value)<0||Number(priority.value)>1000;});
        let submitted=null;
        const save=actionButton(assignSelected?'Создать и добавить выбранных':'Сохранить категорию','contact.category_save',()=>{
          submitted={name:name.value.trim(),ids:assignSelected?selected.values():[]};
          return {...(category?{id:category.id}:{}),name:submitted.name,style:style.value,priority:Number(priority.value)};
        },data.revision,{onResult:async result=>{
          if(!assignSelected||!submitted?.ids.length){await saved(result);return;}
          // Creation and membership are separate revision-checked operations.
          // Never guess the new opaque ID or retry an uncertain second action.
          state.dirty=false;
          try{
            if(!active()||!state.client)throw Error('contacts_unavailable');
            const latest=await state.client.get(contactQuery({offset:0}));
            if(!active()||!contactsReady(latest))throw Error('contacts_stale');
            const created=latest.categories.filter(item=>!categories.some(before=>before.id===item.id)&&item.name===submitted.name);
            if(created.length!==1)throw Error('contacts_stale');
            const applied=await state.client.action('contact.category_members',categoryMembersPayload(created[0].id,submitted.ids),latest.revision);
            if(!active())return;
            if(!applied||typeof applied!=='object'||applied.confirmation)throw Error('contacts_unconfirmed');
          }catch{
            if(!active())return;
            ui.notify?.('Категория создана, но добавление людей не подтверждено. Выбор сохранён. Обновите список и проверьте состав категории.');
            await ui.reloadContacts(state.contactFilters||{});
            return;
          }
          await saved({message:'Категория создана. Добавлено людей: '+submitted.ids.length+'.'},{clear:true});
        }});
        save.disabled=!name.value.trim();
        const cancel=button('Назад',async()=>{if(!state.dirty||await ui.confirm('Закрыть редактирование?','Несохранённое название будет потеряно.','Закрыть')){state.dirty=false;replace(editor);}},'quiet');
        const advanced=el('details',{class:'contact-category-advanced'},el('summary',{},'Дополнительные правила'),field('Приоритет от 0 до 1000',priority),notice('Больше число — выше приоритет. При равенстве действует первая категория в списке. Индивидуальная манера человека всегда важнее. Флирт и стёб здесь не включаются.'));
        replace(editor,card(category?'Изменить категорию':'Новая категория','◫',[field('Название',name),field('Манера',style),assignSelected&&notice('После создания добавим всех выбранных людей: '+selected.ids.size+', включая выбор на других страницах. Существующие категории сохранятся.'),advanced,el('div',{class:'form-actions'},save,cancel)]));editor.scrollIntoView?.({behavior:'smooth',block:'start'});name.focus?.();
      };
      return show();
    }
    const categoryRows=categories.map(category=>el('div',{class:'contact-category-row'},button(el('div',{class:'row-content'},el('strong',{},category.name),el('span',{class:'field-hint'},category.count+' контактов · '+styleCopy(category.style)),el('span',{class:'field-hint'},'Посмотреть людей →')),()=>load({filterValue:category.id,resetQuery:true,showPeople:true}),'quiet contact-category-open',{'aria-label':'Люди в категории «'+category.name+'»'}),
      button('Изменить',()=>editCategory(category),'quiet'),actionButton('Удалить','contact.category_delete',{id:category.id},data.revision,{confirmation:['Удалить категорию?', 'Контакты и их индивидуальные разрешения сохранятся. Категория «'+category.name+'» и выданный через неё учебный доступ будут удалены.','Удалить',true],onResult:async result=>{if(state.contactFilters?.category===category.id)state.contactFilters={...state.contactFilters,category:'',offset:0};await saved(result);}},'quiet')));
    const selectShown=button('Выбрать показанных',()=>{if(!selected.visible(data.items.map(person=>person.id),true))replace(message,notice('Выберите не больше '+MAX_SELECTION+' человек за один раз.','warn'));refresh();},'quiet');
    replace(bulk,count,message,field('Категория для выбранных',target),impact,el('div',{class:'form-actions'},added,removed,button('Новая категория для выбранных',()=>editCategory(null,true),'secondary'),button('Снять весь выбор',()=>{selected.clear();refresh();},'quiet')));
    const peoplePanel=el('div',{'data-contact-panel':'people'},el('section',{class:'card contact-directory','aria-label':'Список людей'},[el('div',{class:'contact-search'},field('Поиск по имени или тегу',query),button('Найти',()=>load(),'secondary')),field('Категория',filter),
      el('div',{class:'contact-list-heading'},el('p',{class:'field-hint','aria-label':'Найдено: '+data.total+'. Поиск по всему списку.'},'Найдено: '+data.total),selectShown),bulk,
      people.length?el('ul',{class:'contact-list'},people):notice('По этому запросу контактов не найдено. Измените поиск или категорию.'),
      el('div',{class:'form-actions'},button('Предыдущие',()=>load({offset:Math.max(0,data.offset-data.limit)}),'quiet',{disabled:data.offset===0}),button('Следующие',()=>load({offset:data.next_offset}),'quiet',{disabled:data.next_offset===null}))]));
    const categoriesPanel=el('div',{'data-contact-panel':'categories'},card('Мои категории','◫',categoryRows.length?categoryRows:notice('Создайте первую категорию, чтобы группировать контакты.')));
    const sectionButtons=[];
    const showSection=section=>{state.contactSection=section;peoplePanel.hidden=section!=='people';categoriesPanel.hidden=section!=='categories';sectionButtons.forEach(([id,node])=>node.setAttribute('aria-pressed',String(id===section)));};
    const sections=el('div',{class:'segmented contact-section-tabs',role:'group','aria-label':'Люди или категории'},[['people','Люди'],['categories','Категории']].map(([section,label])=>{const node=button(label,()=>showSection(section));sectionButtons.push([section,node]);return node;}));
    const sync=contactSyncCopy(data.contact_sync);
    replace(root,intro('Люди и категории','Найдите человека или соберите нужных людей в категорию.','ВАШИ КОНТАКТЫ'),
      sync&&el('p',{class:'field-hint'},sync.text),sync?.warning&&notice(sync.warning,'warn'),
      sections,el('div',{class:'form-actions contact-primary-actions'},button('Добавить из Telegram',()=>pick(),'secondary'),button('Создать категорию',()=>editCategory(),'secondary')),
      selectionBar,editor,peoplePanel,categoriesPanel,
      el('details',{class:'details-disclosure contact-access'},el('summary',{},'Доступ и разрешения'),
        el('p',{class:'field-hint'},'Учебный доступ можно настроить сразу для всей категории. Личные сведения разрешаются отдельно.'),
        el('div',{class:'button-group'},linkButton('Учебный доступ','academic','quiet'),linkButton('Личные факты и разрешения','privacy','quiet'))));
    showSection(state.contactSection==='categories'?'categories':'people');
    refresh();
  }
  return {renderContacts};
}
