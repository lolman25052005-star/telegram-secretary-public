import {Client, ApiError, safeMessage, isDemoLocation, initials, formatDate, timeLeft, downloadText, normalizedRoute, createHomeScreenController, homeScreenCopy, readThemePreference, saveThemePreference, effectiveTheme, canResumeRefresh, freshnessLabel, overviewCount, proposedDurationNotice} from './api.mjs';
import {replyModelName} from './api.mjs';
import {createVoiceInput} from './voice.mjs';
import {createPersonalizationViews} from './personalization.mjs';
import {createTimingView} from './timing.mjs';
import {createAcademicViews} from './academic.mjs';
import {createExportViews, exportStatus} from './exports.mjs';
import {createAssistantView} from './assistant.mjs';
import {createSpeechPlayback} from './speech.mjs';
import {createContactViews,contactQuery,privacyQuery,createRecipientPicker,createDialogBrowser} from './contacts.mjs';

const $ = id => document.getElementById(id);
const root = $('main');
let telegram = globalThis.Telegram?.WebApp;
const state = {client:null, bootstrap:{}, route:'overview', generation:0, controller:null, dirty:false, demo:false, authenticated:false, starting:false, loading:false, mutating:0, loadedAt:0, hiddenAt:0, theme:'system'};
let appearanceStorage;try{appearanceStorage=globalThis.localStorage;}catch{}
state.theme=readThemePreference(appearanceStorage);
const systemAppearance=globalThis.matchMedia?.('(prefers-color-scheme: dark)');
const SOURCE_NAMES = {all:'Все',gmail:'Gmail',yandex:'Яндекс',university:'Университет'};
const MODELS = [{id:'auto',name:'Авто'},{id:'luna',name:'Стандартный'},{id:'sol',name:'Для сложных задач'}];
const STYLES = [{id:'mock',name:'Насмешка',description:'Сарказм и ироничные подколы по сказанному.'},
  {id:'aggressive',name:'Агрессия',description:'Резкий прямой отпор в перепалке.'},
  {id:'aggressive_mock',name:'Агрессия + насмешка',description:'Резкость и сарказм вместе.'}];
const NAV = [{id:'overview',label:'Помощник',icon:'✧'},{id:'contacts',label:'Люди',icon:'◯'},
  {id:'desk',label:'Дела',icon:'◫'},{id:'files',label:'Файлы',icon:'▤'},{id:'settings',label:'Настройки',icon:'⚙'}];
const PARENTS = {dialogs:'contacts',mail:'desk',calendar:'desk',ask:'overview',context:'settings',summaries:'desk',notifications:'settings',help:'settings',status:'settings',storage:'settings',privacy:'settings',archives:'contacts',personalization:'settings',drafts:'desk',timing:'settings',files:'overview',search:'files',academic:'settings',exports:'settings'};
let toastTimer;
let voiceInput=null;
let homeScreen=null;
let telegramBound=false;
function disposeVoice(){voiceInput?.dispose();voiceInput=null;state.assistantView?.dispose?.();state.assistantView=null;}
function disposeHome(){homeScreen?.dispose();homeScreen=null;}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key,value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key === 'text') node.textContent = String(value);
    else if (key.startsWith('on') && typeof value === 'function') node.addEventListener(key.slice(2).toLowerCase(),value);
    else if (key === 'value') node.value = value;
    else node.setAttribute(key, value === true ? '' : String(value));
  }
  for (const child of children.flat(Infinity)) if (child !== null && child !== undefined && child !== false) node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  return node;
}
function replace(node,...children){node.replaceChildren(...children.flat(Infinity).filter(child=>child!==undefined&&child!==null&&child!==false));}
function button(text, onClick, kind = 'secondary', extra = {}) { return el('button',{type:'button',class:`button ${kind}`,onClick,...extra},text); }
function linkButton(text, route, kind = 'secondary') { return button(text, () => navigate(route),kind); }
function textLink(text, route) { return el('button',{class:'text-button',type:'button',onClick:() => navigate(route)},text); }
function pill(text, kind = '') { return el('span',{class:`pill ${kind}`},text); }
function notice(text, kind='') { return el('div',{class:`notice ${kind}`,role:kind === 'error' ? 'alert' : 'note'},text); }
function intro(title, description, eyebrow = 'СЕКРЕТАРЬ', actions = []) {
  return el('section',{class:'page-intro'},el('div',{},el('p',{class:'eyebrow'},eyebrow),el('h1',{},title),description && el('p',{class:'page-description'},description)),
    actions.length > 0 && el('div',{class:'page-actions'},actions));
}
function card(title, symbol, children, action = null, className='') {
  return el('section',{class:`card ${className}`}, title && el('div',{class:'card-head'},el('div',{class:'card-heading'},symbol && el('span',{class:'section-marker','aria-hidden':'true'},symbol),el('h2',{},title)), action), children);
}
function empty(title,text,action=null,symbol='◌') { return el('div',{class:'empty-state'},el('span',{class:'empty-symbol','aria-hidden':'true'},symbol),el('h3',{},title),el('p',{},text),action); }
function toast(text) { clearTimeout(toastTimer); $('toast').textContent = String(text).slice(0,300); $('toast').hidden=false; toastTimer=setTimeout(() => {$('toast').hidden=true;},4200); }
function available(feature) { return state.bootstrap.capabilities?.[feature] !== false; }
function botLink() {
  const username=state.bootstrap.bot_username;
  return typeof username==='string' && /^[A-Za-z0-9_]{5,32}$/.test(username) ? 'https://t.me/'+username : null;
}
function openBot() { const url=botLink(); if (!url) return; if (telegram?.openTelegramLink) telegram.openTelegramLink(url); else window.open(url,'_blank','noopener,noreferrer'); }
function unavailable(text='Эта функция пока доступна через меню бота.') {
  return card('',null,empty('Пока не подключено',text,botLink() ? button('Открыть чат бота',openBot,'quiet') : linkButton('К помощнику','overview','quiet')));
}
function setConnection(kind,text) { $('connection-state').dataset.state=kind; $('connection-state').textContent=text; }
function loadingStart(){
  root.setAttribute('aria-busy','true');setConnection('loading','Подключение');
  replace(root,el('div',{class:'loading-screen',role:'status'},el('div',{class:'brand-mark large','aria-hidden':'true'},'с'),el('h1',{},'Подключаем секретаря'),el('p',{},'Проверяем ваш доступ через Telegram.'),el('div',{class:'loading-track','aria-hidden':'true'})));
}
function startupError(error){
  clearContactState();
  const needsLogin=['unauthorized','expired_session','forbidden'].includes(error?.code)||error?.status===401||error?.status===403;
  state.authenticated=false;state.loadedAt=0;state.loading=false;$('refresh').hidden=true;root.setAttribute('aria-busy','false');
  setConnection('error',needsLogin?'Нужен вход':'Нет соединения');
  replace(root,intro(needsLogin?'Откройте через Telegram':'Не удалось подключиться',needsLogin?'Ваши данные доступны только из подтверждённого Telegram-аккаунта.':'Проверьте интернет и попробуйте подключиться ещё раз.','ЛИЧНЫЙ СЕКРЕТАРЬ'),
    card('',null,[empty(needsLogin?'Нужен новый вход':'Секретарь пока недоступен',safeMessage(error),needsLogin?button('Закрыть и открыть заново',()=>{if(telegram?.close)telegram.close();else location.reload();},'quiet'):button('Повторить подключение',()=>start(),'quiet'),'⌁'),
      needsLogin&&el('p',{class:'field-hint'},'Откройте иконку секретаря на телефоне или кнопку приложения в профиле бота. Обычная ссылка в браузере не подтверждает вашу личность.')]));
}
function requestError(error, container = root) {
  if (error?.name === 'AbortError') return;
  if (error?.status === 401 || error?.code === 'unauthorized' || error?.code === 'expired_session' || error?.code === 'forbidden') {
    disposeVoice();state.authenticated=false; state.bootstrap={}; state.client?.dispose();
    startupError(error);
    return;
  }
  const box=notice(safeMessage(error),'error');
  box.append(el('div',{class:'button-group'},button('Обновить данные',() => loadRoute(state.route),'secondary small')));
  container.append(box); setConnection('error','Нет обновления');
}
async function confirm(title,text,accept='Подтвердить',danger=false) {
  const modal=$('modal'); if (modal.open) return false;
  const previous=document.activeElement;
  return new Promise(resolve => {
    let settled=false;
    const cancel=event=>{event.preventDefault();finish(false);};
    const outside=event=>{if(event.target===modal){const rect=modal.getBoundingClientRect();if(event.clientY<rect.top||event.clientY>rect.bottom||event.clientX<rect.left||event.clientX>rect.right)finish(false);}};
    const finish=value => {if(settled)return; settled=true; modal.removeEventListener('cancel',cancel);modal.removeEventListener('click',outside);modal.close(); modal.replaceChildren(); previous?.focus?.(); resolve(value);};
    modal.replaceChildren(el('h2',{id:'modal-title'},title),el('p',{},text),el('div',{class:'form-actions'},
      button('Назад',() => finish(false),'secondary', {autofocus:true}),button(accept,() => finish(true),danger ? 'danger' : '')));
    modal.addEventListener('cancel',cancel);modal.addEventListener('click',outside);
    modal.showModal();
  });
}
function current(gen) { return state.generation===gen && state.authenticated; }
async function mutate(source, action, payload, revision, {onResult, confirmation, reviewedDraft=false, reviewStillCurrent, refresh=true}={}) {
  if (source.disabled) return;
  if(action.startsWith('draft.')&&state.mutating){toast('Предыдущее действие ещё завершается. Дождитесь результата.');return;}
  state.mutating=(state.mutating||0)+1;
  const gen=state.generation; const oldText=source.textContent;let delivered=false,sendStarted=false,draftRejected=false;
  source.disabled=true; source.textContent='Подождите…'; source.setAttribute('aria-busy','true');
  try {
    // A send can reach Telegram on this first request. A lost reply
    // must never turn the same button into an automatic new-id retry.
    sendStarted=['file.send','draft.send'].includes(action);
    let result=await state.client.action(action,payload,revision);
    if(result.confirmation)sendStarted=false;
    delivered=['draft.send','file.send'].includes(action)&&result.delivery_state==='sent';
    if(!current(gen))return;
    if(result.confirmation){
      if(typeof result.confirmation.token!=='string'||result.confirmation.token.length<16||result.confirmation.token.length>1024)throw new ApiError('unknown','Не удалось подготовить подтверждение.');
      const details=confirmation||['Подтвердить действие?',result.confirmation.message||'Проверьте выбранное действие перед подтверждением.','Подтвердить'];
      // The owner already sees the exact recipient and saved text beside the
      // approval button. Only that draft action may consume its token directly.
      // Unverified sources retain their separate explicit acknowledgement.
      const approvedHere=action==='draft.send'&&reviewedDraft===true&&payload.acknowledge_unverified_source!==true;
      if(!approvedHere&&!await confirm(...details))return;
      if(!current(gen))return;
      if(action==='draft.send'&&reviewStillCurrent&&!reviewStillCurrent())throw new ApiError('draft_context_changed','Проверьте текст перед отправкой.');
      sendStarted=['file.send','draft.send'].includes(action);
      result=await state.client.action(action,{...payload,confirmation_token:result.confirmation.token},revision);
      delivered=['draft.send','file.send'].includes(action)&&result.delivery_state==='sent';
      if(result.confirmation)throw new ApiError('stale','Подтверждение устарело.');
    }else if(confirmation&&!delivered){throw new ApiError('unknown','Сервер не подтвердил подготовку действия. Обновите данные.');}
    if(!current(gen)) {toast('Действие завершено. Обновите раздел, чтобы увидеть результат.');return;}
    setConnection('ready',freshnessLabel(state));
    if(onResult) await onResult(result);
    else {toast(result.message || 'Сохранено');if(refresh){state.dirty=false;await loadRoute(state.route);}}
  } catch(error){
    draftRejected=action==='draft.send'&&!delivered&&['draft_paused','draft_context_changed','draft_expired','draft_revoked','draft_rejected','draft_connection_unavailable','draft_document_unverified','draft_confirmation_expired'].includes(error?.code);
    if(current(gen))requestError(error,source.closest('.card') || root);
  }
  finally{state.mutating=Math.max(0,state.mutating-1);source.disabled=delivered||sendStarted||draftRejected;source.textContent=delivered?'Отправлено':draftRejected?'Обновите ответ':sendStarted?'Проверьте статус доставки':oldText;source.removeAttribute('aria-busy');}
}
function actionButton(label,action,payload,revision,options={},kind='secondary') {
  const node=button(label,() => mutate(node,action,typeof payload==='function'?payload():payload,revision,options),kind); return node;
}
function list(items,render,emptyNode) { return items.length?el('ul',{class:'list'},items.map((item,index)=>el('li',{class:'list-item'},render(item,index)))):emptyNode; }
function rows(items){return Array.isArray(items)?items:[];}
function dateTime(value){return formatDate(value);}
function allDayRange(item){
  const start=new Date(item.start),end=new Date(item.end);
  const first=formatDate(item.start,{time:false});
  if(!item.start||!item.end||Number.isNaN(start.getTime())||Number.isNaN(end.getTime()))return first;
  const last=new Date(end.getTime()-86400000);
  return last>start?`${first} — ${formatDate(last.toISOString(),{time:false})}`:first;
}
function eventWhen(item) {
  if(item.display_start){
    if(item.all_day)return 'Сегодня · весь день'+(item.continued_from_previous_day||item.continues_next_day?' · многодневное событие':'');
    const end=item.display_end?.slice(11,16)==='00:00'?'24:00':timeOnly(item.display_end);
    return `${timeOnly(item.display_start)} — ${end}`+(item.continued_from_previous_day?' · началось вчера':'')+(item.continues_next_day?' · продолжится завтра':'');
  }
  return item.all_day ? `${allDayRange(item)} · весь день` : `${dateTime(item.start)} — ${timeOnly(item.end)}`;
}
function timeOnly(value){const date=new Date(value);return !value||Number.isNaN(date.getTime())?'время уточняется':new Intl.DateTimeFormat('ru-RU',{timeZone:'Europe/Moscow',hour:'2-digit',minute:'2-digit'}).format(date);}
function modelName(model){return MODELS.find(item=>item.id===model)?.name||'Авто';}
function dialogModelHint(item){
  if(item.model==='luna'||item.model==='sol')return `Режим «${modelName(item.model)}» закреплён только за этим диалогом. «Общая» вернёт выбор из настроек.`;
  if(item.global_model==='luna'||item.global_model==='sol')return `Общий выбор — ${modelName(item.global_model)}. Изменения общей модели будут действовать и здесь.`;
  if(item.global_model==='auto')return 'Общий режим «Авто»: программа выбирает режим обработки по сложности запроса. Изменения общей настройки будут действовать и здесь.';
  return 'Используется общая настройка модели. Её можно посмотреть в разделе «Настройки».';
}
function recentMemory(item){return rows(item.memory_recent).filter(entry=>entry&&typeof entry.text==='string').slice(-5);}
function localFlag(value){return {enabled:'Включено',disabled:'Выключено',invalid:'Нужна проверка',configured:'Настроено'}[value]||'Не проверено';}
function countLabel(value,limited=false){return Number.isInteger(value)&&value>=0?String(value)+(limited?' или больше':''):'Не удалось проверить';}
function journalState(value){
  return ({preparing:{label:'Готовится',tone:'amber',message:'Подготовка начата. Завершение пока не подтверждено.'},
    ready:{label:'Текст готов',tone:'',message:'Текст сохранён. Доставка в Telegram ещё не подтверждена.'},
    delivered:{label:'Доставлено в Telegram',tone:'green',message:'Telegram подтвердил отправку этой записи.'},
    uncertain:{label:'Доставка не подтверждена',tone:'amber',message:'Результат отправки в Telegram не подтверждён. Автоматического повтора нет.'},
    error:{label:'Не отправлено',tone:'amber',message:'Telegram отклонил отправку. Текст сохранён; автоматического повтора нет.'},
    unavailable:{label:'Текст недоступен',tone:'neutral',message:'Для этой записи сейчас нет доступного текста.'}})[value]||{label:'Статус неизвестен',tone:'neutral',message:'Обновите историю, чтобы проверить статус записи.'};
}
function journalKind(value){return {summary:'Сводка диалогов',important:'Важное сообщение',edit:'Изменение сообщения',delete:'Удаление сообщения'}[value]||'Запись';}
function journalDate(value){return typeof value==='number'&&Number.isFinite(value)&&value>0?dateTime(value*1000):'Дата не указана';}
function styleName(style){return STYLES.find(item=>item.id===style)?.name||'Без особого стиля';}
function relative(value){const date=new Date(value);return !value||Number.isNaN(date.getTime())?'':formatDate(value,{time:false});}
function connectionName(status){return {ready:'Подключено',configured:'Пересылка не проверена',pending:'Нужна настройка',error:'Нужна проверка',disabled:'Выключено'}[status]||'Нет подтверждения';}
function calendarTile(item,index=0){const date=new Date(item.display_start||item.start);const day=!Number.isNaN(date.getTime())?new Intl.DateTimeFormat('ru-RU',{day:'numeric',timeZone:'Europe/Moscow'}).format(date):String(index+1);const month=!Number.isNaN(date.getTime())?new Intl.DateTimeFormat('ru-RU',{month:'short',timeZone:'Europe/Moscow'}).format(date):'встреча';return el('div',{class:'day-tile','aria-hidden':'true'},el('strong',{},day),el('small',{},month));}
function eventRow(item,index=0){const selectable=typeof item.id==='string'&&item.id.length>0;return el(selectable?'button':'div',{class:'row-link',...(selectable?{type:'button',onClick:()=>navigate('calendar/'+encodeURIComponent(item.id))}:{})},calendarTile(item,index),el('div',{class:'row-content event-stripe '+(index%2?'green':'')},el('span',{class:'row-title'},item.title||'Без названия'),el('p',{class:'row-meta time-label'},eventWhen(item)),item.location&&el('p',{class:'row-preview'},item.location)),selectable&&el('span',{class:'chevron','aria-hidden':'true'},'›'));}
function mailRow(item){return el('button',{type:'button',class:'row-link',onClick:()=>navigate('mail/'+encodeURIComponent(item.id))},el('div',{class:'avatar green','aria-hidden':'true'},'✉'),el('div',{class:'row-content'},el('span',{class:'row-title'},item.subject||'Без темы'),el('div',{class:'row-meta'},el('span',{},item.sender||'Отправитель не указан'),pill(SOURCE_NAMES[item.source]||'Почта','neutral')),item.snippet&&el('p',{class:'row-preview'},item.snippet)),el('div',{class:'row-side'},relative(item.received_at),el('div',{class:'chevron','aria-hidden':'true'},'›')));}
function dialogRow(item){const active=item.grok_style&&item.grok_style!=='normal'&&timeLeft(item.grok_expires_at)!=='Завершён';return el('button',{class:'row-link',type:'button',onClick:()=>navigate('dialogs/'+encodeURIComponent(item.id))},el('div',{class:'avatar','aria-hidden':'true'},initials(item.name||item.username)),el('div',{class:'row-content'},el('span',{class:'row-title'},item.name||item.username||'Собеседник'),el('div',{class:'row-meta'},item.username&&el('span',{},'@'+String(item.username).replace(/^@/,'')),pill(item.excluded?'Автоответы выключены':active?'Grok · '+timeLeft(item.grok_expires_at):item.model==='auto'?'Общая'+(item.global_model?' · '+modelName(item.global_model):''):modelName(item.model),item.excluded?'neutral':active?'amber':'green'))),el('span',{class:'chevron','aria-hidden':'true'},'›'));}
function quick(title,description,symbol,route){return el('button',{type:'button',class:'quick-card',onClick:()=>navigate(route)},el('span',{class:'section-marker','aria-hidden':'true'},symbol),el('strong',{},title),el('small',{},description));}
function homeScreenCard(){
  disposeHome();const text=el('p',{class:'field-hint',role:'status'});const action=button('Проверяем устройство…',()=>{
    if(homeScreenCopy(homeScreen?.status).canAdd)homeScreen.add();else homeScreen?.check();
  },'quiet small');
  const item=card('',null,[el('div',{class:'launcher-copy'},el('span',{class:'launcher-icon','aria-hidden':'true'},'↗'),el('div',{},el('h2',{},'Всегда под рукой'),text)),action],null,'launcher-card');
  homeScreen=createHomeScreenController(state.demo?null:telegram,value=>{
    const copy=homeScreenCopy(value);text.textContent=state.demo?'Ярлык добавляется только в настоящем Telegram. Здесь вы видите демонстрацию интерфейса.':copy.text;
    action.textContent=copy.label;action.disabled=['checking','unsupported','added'].includes(value);item.dataset.state=value;
  });homeScreen.check();return item;
}
function field(label,input,hint=''){const id='field-'+Math.random().toString(36).slice(2);input.id=id;return el('div',{class:'field'},el('label',{for:id},label),input,hint&&el('p',{class:'field-hint'},hint));}
function trackedArea(value,max,placeholder){const input=el('textarea',{value,maxlength:max,placeholder});input.addEventListener('input',()=>{state.dirty=true;});return input;}
function voiceFor(input,purpose,limit){
  if(state.bootstrap.capabilities?.voice_input!==true)return notice('Голосовой ввод в этом мини-приложении пока недоступен. Можно отправить голосовое в чат бота.');
  const warning=el('p',{class:'field-hint',role:'status'});
  voiceInput=createVoiceInput({purpose,transcribe:(blob,kind,signal)=>state.client.transcribe(blob,kind,signal),openChat:botLink()?openBot:null,
    onText:text=>{input.value=input.value.trim()?input.value+'\n\n'+text:text;input.dispatchEvent(new Event('input',{bubbles:true}));warning.textContent=input.value.length>limit?`В форме ${input.value.length} символов. Сократите текст до ${limit} перед отправкой.`:'Расшифровка добавлена. Проверьте текст, затем нажмите основную кнопку формы.';input.focus();},
    onError:error=>{if(error.status===401||['unauthorized','expired_session','forbidden'].includes(error.code))requestError(error);else warning.textContent=safeMessage(error);}});
  input.addEventListener('input',()=>{if(input.value.length<=limit)warning.textContent='';});
  return el('div',{},voiceInput.node,warning);
}
function guardTextAction(node,input,limit,emptyMessage){node.addEventListener('click',event=>{if(!input.value.trim()||input.value.length>limit){event.stopImmediatePropagation();toast(input.value.length>limit?`Сократите текст до ${limit} символов перед отправкой.`:emptyMessage);}},{capture:true});}
function modelPicker(value,onChange,autoLabel='Авто'){return el('div',{class:'segmented',role:'group','aria-label':'Выбор модели'},MODELS.map(model=>button(model.id==='auto'?autoLabel:model.name,event=>onChange(model.id,event),'',{'aria-pressed':String(value===model.id),'data-model':model.id})));}
function metadata(values){return el('dl',{class:'metadata'},values.filter(([,value])=>value!==undefined&&value!==null&&value!=='').flatMap(([label,value])=>[el('dt',{},label),el('dd',{},value)]));}
function personalViews(){return createPersonalizationViews({el,card,intro,notice,empty,button,linkButton,pill,field,trackedArea,actionButton,replace,root,state,toast,loadDraftPage,loadRecipientPage:filters=>state.client.get('/recipients?'+new URLSearchParams(filters),state.controller?.signal),openRecipient:person=>navigate('personalization/'+encodeURIComponent(person.id))});}
function academicViews(){return createAcademicViews({el,card,intro,notice,button,linkButton,field,replace,root,confirm,notify:toast,
  saveAcademic:async(action,payload,revision)=>{
    if(state.mutating||state.loading)throw new ApiError('busy','');
    const gen=state.generation;state.mutating++;
    try {const result=await state.client.action(action,payload,revision);if(!current(gen))throw new ApiError('stale','');return result;}
    finally{state.mutating--;}
  },
  reloadAcademic:()=>loadRoute(state.route),
  loadAcademicRecipients:async(query)=>state.client.get(privacyQuery({query}),state.controller?.signal),
  openAcademicRecipient:id=>navigate('academic/'+encodeURIComponent(id))
});}
function exportViews(){
  const gen=state.generation;
  return createExportViews({el,card,intro,notice,button,linkButton,field,replace,root,notify:toast,
    isCurrent:()=>current(gen),markDirty:value=>{state.dirty=value;},reportExportError:error=>requestError(error),
    reloadExports:()=>loadRoute('exports'),
    saveExport:async(action,payload,revision)=>{
      if(state.mutating||state.loading||!current(gen))throw new ApiError('busy','');
      state.mutating++;
      try {const result=await state.client.action(action,payload,revision);if(!current(gen))throw new ApiError('stale','');return result;}
      finally{state.mutating--;}
    }
  });
}
function clearContactState(){delete state.searchQuery;delete state.fileRequest;state.contactSelection?.clear();delete state.contactSelection;delete state.contactFilters;delete state.contactsRevision;delete state.privacyFilters;delete state.pickerPending;}
function assistantView(){
  const gen=state.generation;
  const handle=error=>{if(current(gen)&&(error?.status===401||['unauthorized','expired_session','forbidden'].includes(error?.code)))requestError(error);throw error;};
  const act=async(action,payload,revision)=>{
    if(state.mutating||state.loading||!current(gen))throw new ApiError('busy','');
    state.mutating++;
    try{
      let result=await state.client.action(action,payload,revision);
      if(!current(gen))throw new ApiError('stale','');
      if(action==='assistant_chat_clear'){
        const token=result?.confirmation?.token;
        if(typeof token!=='string'||token.length<16||token.length>1024)throw new ApiError('unknown','');
        if(!await confirm('Начать новый разговор?','Сохранённые вопросы и ответы этого разговора будут удалены. Личная справка и остальные данные останутся.','Начать новый'))return null;
        if(!current(gen))throw new ApiError('stale','');
        result=await state.client.action(action,{confirmation_token:token},revision);
        if(!current(gen)||result?.confirmation)throw new ApiError('stale','');
      }
      return result;
    }catch(error){return handle(error);}
    finally{state.mutating=Math.max(0,state.mutating-1);}
  };
  state.assistantView?.dispose?.();
  state.assistantView=createAssistantView({el,button,linkButton,intro,notice,field,replace,root,notify:toast,safeMessage,
    canAsk:available('ask'),markDirty:value=>{state.dirty=value;},isCurrent:()=>current(gen),
    voice:state.bootstrap.capabilities?.voice_input===true?(input,limit)=>voiceFor(input,'ask',limit):null,
    speech:state.bootstrap.capabilities?.speech_output===true?answerId=>createSpeechPlayback({answerId,
      synthesize:(id,signal)=>state.client.synthesize(id,signal),isCurrent:()=>current(gen),
      onError:error=>{if(current(gen)&&(error.status===401||['unauthorized','expired_session','forbidden'].includes(error.code)))requestError(error);}}):null,
    send:(payload,revision)=>act('ask',payload,revision),clear:revision=>act('assistant_chat_clear',{},revision),
    read:async()=>{try{return await state.client.get('/assistant_chat',state.controller?.signal);}catch(error){return handle(error);}}
  });
  return state.assistantView;
}
function contactViews(){return createContactViews({el,card,intro,notice,button,linkButton,field,actionButton,replace,root,state,navigate,confirm,notify:toast,reloadContacts,openContactPicker});}
async function reloadContacts(filters={}){
  if(!state.authenticated||state.dirty||!state.route.startsWith('contacts'))return;
  state.contactFilters={...filters};const loading=loadRoute(state.route),generation=state.generation;await loading;
  return generation===state.generation&&state.route==='contacts'?{generation,renderTicket:state.contactRenderTicket,route:state.route}:null;
}
async function openContactPicker(person=null){
  if(state.mutating||state.loading||state.dirty)return;
  const gen=state.generation;state.mutating++;
  try{
    const result=await state.client.action('contact.pick',person?{id:person.id}:{},state.contactsRevision);
    if(!current(gen))return;
    if(state.demo){toast(result.message||'Демо: выбор человека открывается в Telegram.');return;}
    const base=botLink(),link=String(result.url||'');
    if(!base||!link.startsWith(base+'?start=')||!/^contacts$|^contact_link_[A-Za-z0-9_-]{16,96}$/.test(link.slice((base+'?start=').length)))throw new ApiError('invalid_response','Не удалось подготовить выбор человека.');
    state.pickerPending=true;
    toast('Выберите людей в Telegram, затем вернитесь в приложение.');
    if(telegram?.openTelegramLink)telegram.openTelegramLink(link);else window.open(link,'_blank','noopener,noreferrer');
  }catch(error){if(current(gen))requestError(error);}
  finally{state.mutating=Math.max(0,state.mutating-1);}
}
async function loadPrivacyPage(filters={}){
  if(state.dirty||state.mutating||state.route!=='privacy')return;
  state.privacyFilters={...filters};await loadRoute('privacy');
}
async function loadDraftPage(offset=0){
  if(state.dirty||state.mutating||!Number.isInteger(offset)||offset<0)return;
  const gen=state.generation,ticket=state.draftPageTicket=(state.draftPageTicket||0)+1;state.draftOffset=offset;
  try{const data=await state.client.get('/drafts?offset='+offset,state.controller?.signal);if(current(gen)&&ticket===state.draftPageTicket&&state.route==='drafts'&&!state.dirty&&!state.mutating){personalViews().renderDrafts(data);state.loadedAt=Date.now();}}
  catch(error){if(current(gen)&&ticket===state.draftPageTicket)requestError(error);}
}
function renderTiming(data){return createTimingView({el,card,intro,notice,button,linkButton,field,actionButton,replace,root,state})(data);}

function renderSearch(){
  const gen=state.generation;let revision=0,timer;
  const query=el('input',{type:'search',value:state.searchQuery||'',maxlength:100,autocomplete:'off',placeholder:'Имя, @ник или слова из файла','aria-label':'Общий поиск'});
  const result=el('div',{class:'unified-results','aria-live':'polite'});
  const sources=[{id:'contacts',title:'Люди',size:30,path:(q,o)=>contactQuery({query:q,offset:o})},
    {id:'dialogs',title:'Диалоги',size:20,path:(q,o)=>'/dialogs?search='+encodeURIComponent(q)+'&offset='+o},
    ...(available('files')?[{id:'files',title:'Сохранённые файлы',size:20,path:(q,o)=>'/files?search='+encodeURIComponent(q)+'&offset='+o}]:[])];
  const valid=ticket=>current(gen)&&ticket===revision;
  const open=(source,item)=>{if(source.id==='files'){delete state.fileRequest;state.fileSource='telegram';state.fileReturn='search';}navigate(source.id+'/'+encodeURIComponent(item.id));};
  async function page(source,box,value,offset,ticket){
    const request=source.request=(source.request||0)+1,stillCurrent=()=>valid(ticket)&&source.request===request;
    replace(box,el('p',{class:'field-hint',role:'status'},'Ищем…'));box.setAttribute('aria-busy','true');
    try{
      const data=await state.client.get(source.path(value,offset),state.controller?.signal);if(!stillCurrent())return;
      if(data.available===false){replace(box,notice('Этот источник пока не подключён.'));return;}
      const items=rows(data.items),next=Number.isInteger(data.next_offset)?data.next_offset:data.has_more===true?offset+source.size:null;
      replace(box,list(items,item=>el('button',{class:'row-link',type:'button',onClick:()=>open(source,item)},
        el('div',{class:'row-content'},el('span',{class:'row-title'},item.name||item.username||'Без названия'),
          source.id==='files'?el('p',{class:'row-preview'},item.preview||fileState(item)):item.username&&el('p',{class:'row-preview'},'@'+item.username.replace(/^@/,''))),el('span',{class:'chevron','aria-hidden':'true'},'›')),
        el('p',{class:'field-hint'},'Совпадений нет')),
        (offset>0||next!==null)&&el('div',{class:'form-actions'},button('Назад',()=>page(source,box,value,Math.max(0,offset-source.size),ticket),'quiet',{disabled:offset===0}),
          el('span',{class:'field-hint'},'Страница '+(Math.floor(offset/source.size)+1)),button('Ещё',()=>page(source,box,value,next,ticket),'quiet',{disabled:next===null})));
    }catch(error){if(!stillCurrent()||error.name==='AbortError')return;if(error.status===401||['unauthorized','expired_session','forbidden'].includes(error.code)){requestError(error);return;}
      replace(box,notice('Поиск здесь не завершён: '+safeMessage(error),'warn'),button('Повторить',()=>page(source,box,value,offset,ticket),'quiet'));
    }finally{if(stillCurrent())box.removeAttribute('aria-busy');}
  }
  function search(){
    clearTimeout(timer);const value=query.value.trim().slice(0,100),ticket=++revision;state.searchQuery=value;
    if(!value){replace(result,empty('Один запрос — несколько источников','Найдите человека, его диалог или сохранённый файл.'));return;}
    const boxes=sources.map(source=>({source,box:el('div')}));replace(result,boxes.map(({source,box})=>card(source.title,null,box)));
    void Promise.all(boxes.map(({source,box})=>page(source,box,value,0,ticket)));
  }
  query.addEventListener('input',()=>{revision++;clearTimeout(timer);replace(result,el('p',{class:'field-hint'},query.value.trim()?'Готовим новый поиск…':'Введите запрос'));timer=setTimeout(()=>{if(current(gen))search();},300);});
  query.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();search();}});
  replace(root,intro('Общий поиск','Люди, диалоги и сохранённые файлы — в одном месте.'),
    card('',null,[el('div',{class:'contact-search'},field('Что найти',query),button('Найти',search,'primary')),
      el('p',{class:'field-hint'},'По именам и @никам людей, названию и прочитанному тексту вложений Telegram. Учебные переписки — через вопрос секретарю. Поиск не обращается к ИИ.')]),result,
    el('div',{class:'button-group'},linkButton('Вопрос секретарю','ask','quiet'),linkButton('Все файлы','files','quiet')));
  search();
}

async function navigate(route,{force=false}={}) {
  if(state.dirty&&!force&&!await confirm('Оставить изменения?','Несохранённый текст будет удалён.','Перейти'))return;
  state.dirty=false; if(location.hash.slice(1)===route)await loadRoute(route);else location.hash=route;
}
function routeParts(route){return route.split('/').filter(Boolean);}
function parentRoute(route){const [section,id,dialog]=routeParts(route);return section==='files'&&id==='dialog'&&dialog?'dialogs/'+dialog:section==='context'?'settings':id?section:PARENTS[section]||'overview';}
function renderNavigation(route){const section=routeParts(route)[0];let selected=section;for(let depth=0;depth<5&&!NAV.some(item=>item.id===selected);depth++)selected=PARENTS[selected]||'overview';
  $('navigation').replaceChildren(...NAV.map(item=>el('a',{class:'nav-link',href:'#'+item.id,'aria-current':selected===item.id?'page':null,onClick:event=>{event.preventDefault();navigate(item.id);}},el('span',{class:'nav-icon','aria-hidden':'true'},item.icon),el('span',{},item.label))));
  const names={overview:'Помощник',desk:'Дела',search:'Общий поиск',dialogs:'Диалоги',mail:'Почта',calendar:'Календарь',settings:'Настройки',ask:'Помощник',context:'Контекст',summaries:'Сводки',notifications:'Уведомления',status:'Состояние бота',help:'Помощь',storage:'Хранилище',privacy:'Приватность',contacts:'Люди и категории',archives:'Архивы',personalization:'Мой стиль',drafts:'Черновики',timing:'Скорость ответов',files:'Файлы',academic:'Учебные чаты',exports:'Выгрузки чатов'};
  $('section-label').textContent=names[section]||'Секретарь';$('back').hidden=route==='overview';
  if(!state.demo&&telegram?.BackButton&&telegram.isVersionAtLeast?.('6.1')){if(route==='overview')telegram.BackButton.hide();else telegram.BackButton.show();}
}
async function loadRoute(route='overview') {
  if(!state.authenticated)return;
  disposeVoice();disposeHome();
  route=normalizedRoute(route);
  state.route=route;state.generation+=1;const gen=state.generation;state.loading=true;state.loadedAt=0;
  setConnection('loading',freshnessLabel(state));
  state.controller?.abort();state.controller=new AbortController();const signal=state.controller.signal;
  renderNavigation(route);root.setAttribute('aria-busy','true');replace(root,el('div',{class:'skeleton short','aria-label':'Загрузка раздела',role:'status'}),el('div',{class:'skeleton'}),el('div',{class:'skeleton'}));
  try{
    const [section,encoded]=routeParts(route);const id=encoded?decodeURIComponent(encoded):'';let data;
    if(section==='overview'||section==='ask'){
      const [settings,chat]=await Promise.all([state.client.get('/settings',signal),state.client.get('/assistant_chat',signal)]);
      if(current(gen))assistantView().renderAssistant(chat,settings);
    }
    else if(section==='desk'){
      const values=await Promise.all([state.client.get('/bootstrap',signal),state.client.get('/personalization',signal).catch(error=>{if(error.name==='AbortError')throw error;return {available:false,ready:false};})]);
      data=values[0];if(current(gen)){state.bootstrap=data;renderOverview(data,values[1]);void hydrateOverview(data,values[1],gen,signal);}
    }
    else if(section==='search'){if(current(gen))renderSearch();}
    else if(section==='dialogs'){data=await state.client.get(id?'/dialogs?id='+encodeURIComponent(id):'/dialogs?offset=0',signal);if(current(gen))id?renderDialog(data):renderDialogs(data);}
    else if(section==='mail'){data=await state.client.get(id?'/mail?id='+encodeURIComponent(id):'/mail?source=all',signal);if(current(gen))id?renderMailDetail(data):renderMail(data);}
    else if(section==='calendar'){
      const detail=id&&!['new','preview','today','week'].includes(id);
      data=await state.client.get(detail?'/calendar?id='+encodeURIComponent(id):'/calendar?view='+(id==='week'?'week':'today'),signal);
      if(current(gen))id==='new'?renderCalendarNew():detail?renderCalendarEvent(data,id):renderCalendar(data);
    }
    else if(section==='context'){data=await state.client.get('/context?scope='+(id==='business'?'business':'personal'),signal);if(current(gen))renderContext(data);}
    else if(id&&['notifications','summaries'].includes(section)){data=await state.client.get('/journal?scope='+section+'&id='+encodeURIComponent(id),signal);if(current(gen))renderJournalDetail(data,section);}
    else if(['settings','status','notifications','summaries'].includes(section)){data=await state.client.get(section==='status'?'/status':'/settings',signal);if(current(gen))({settings:renderSettings,status:renderStatus,notifications:renderNotifications,summaries:renderSummaries}[section])(data);}
    else if(section==='storage'){
      data=await state.client.get('/storage'+(id?'?offset='+encodeURIComponent(id):''),signal);
      if(current(gen))renderStorage(data);
    }
    else if(section==='files'){
      const scope=id==='dialog'?routeParts(route)[2]||'':'';
      if(scope)state.fileSource='telegram';
      data=await state.client.get((scope?'/files?dialog='+encodeURIComponent(scope)+'&offset=0':id?'/files?id='+encodeURIComponent(id):'/files?offset=0'+(state.fileSource==='gmail'?'&source=gmail':''))+(state.fileRequest?'&request='+encodeURIComponent(state.fileRequest.id)+(!id?'&search='+encodeURIComponent(state.fileRequest.filename.slice(0,100)):''):''),signal);
      if(current(gen))id&&!scope?renderFileDetail(data):renderFiles(data,scope);
    }
    else if(section==='privacy'){data=await state.client.get(privacyQuery(id?{id}:state.privacyFilters||{}),signal);if(current(gen))renderPrivacy(data,id);}
    else if(section==='contacts'){data=await state.client.get(contactQuery(id?{id}:state.contactFilters||{}),signal);if(current(gen))contactViews().renderContacts(data,id);}
    else if(section==='academic'){data=await state.client.get('/academic'+(id?'?recipient='+encodeURIComponent(id):''),signal);if(current(gen))academicViews().renderAcademic(data);}
    else if(section==='exports'){data=await state.client.get('/exports',signal);if(current(gen))exportViews().renderExports(data);}
    else if(section==='archives'){data=await state.client.get('/archive',signal);if(current(gen))renderArchives(data);}
    else if(section==='personalization'){data=await state.client.get('/personalization'+(id?'?id='+encodeURIComponent(id):''),signal);if(current(gen))personalViews().renderPersonalization(data);}
    else if(section==='timing'){data=await state.client.get('/timing'+(id?'?id='+encodeURIComponent(id):''),signal);if(current(gen))renderTiming(data);}
    else if(section==='drafts'){data=await state.client.get('/drafts'+(id?'?id='+encodeURIComponent(id):'?offset=0'),signal);if(current(gen)){state.draftOffset=0;personalViews().renderDrafts(data);}}
    else if(section==='help'){if(current(gen))renderHelp();}
    if(current(gen)){state.loadedAt=Date.now();state.loading=false;setConnection('ready',freshnessLabel(state));$('connection-state').title=state.demo?'Это примеры, а не ваши письма или события.':'Время получения данных этого раздела. Нажмите ↻ для новой проверки.';$('refresh').hidden=false;root.focus({preventScroll:true});window.scrollTo({top:0,behavior:'instant'});}
  }catch(error){if(current(gen)&&error.name!=='AbortError'){replace(root,intro('Пока не удалось загрузить','Данные не изменены. Проверьте соединение и обновите раздел.'));requestError(error);}}
  finally{if(current(gen)){state.loading=false;root.setAttribute('aria-busy','false');}}
}

async function hydrateOverview(base,personalization,gen,signal){
  const data={...base,counts:{},approvals:{status:'loading'},counts_meta:{dialogs:{status:'loading'},mail:{status:'loading'},events:{status:'loading'}}};
  const render=()=>{if(current(gen)&&state.route==='desk'&&!state.mutating&&!state.dirty){disposeHome();renderOverview(data,personalization);}};
  render();
  await Promise.all([['dialogs','/dialogs?offset=0'],['mail','/mail?source=all'],['events','/calendar?view=today'],['approvals','/drafts?offset=0']].map(async([key,path])=>{
    try{
      const result=await state.client.get(path,signal);
      if(!current(gen))return;
      if(key==='approvals'){data.approvals={...result,status:'ready'};render();return;}
      const items=rows(key==='events'?result.events:result.items);
      data[key]=items;
      data.counts[key]=key==='dialogs'&&Number.isInteger(result.total)?result.total:items.length;
      data.counts_meta[key]={status:result.status==='error'?'error':'ready',limited:key==='events'?result.limited:key==='mail'?items.length===20:result.has_more&&result.total===undefined,scope:key==='dialogs'&&Number.isInteger(result.total)?'total':'loaded'};
      if(result.note)data[key+'_note']=result.note;
    }catch(error){
      if(error?.name==='AbortError'||!current(gen))return;
      if(error?.status===401||['unauthorized','expired_session','forbidden'].includes(error?.code)){requestError(error);return;}
      if(key==='approvals')data.approvals={status:'error'};
      data.counts_meta[key]={status:'error'};data[key+'_note']=safeMessage(error);
    }
    render();
  }));
}

function overviewEmpty(data,key,title,route){
  const status=data.counts_meta?.[key]?.status;
  if(status==='loading')return empty('Загружаем…','Свежие данные появятся здесь автоматически.');
  if(status==='error')return empty('Не удалось обновить',data[key+'_note']||'Проверьте подключение и повторите загрузку.',textLink('Открыть раздел',route));
  return empty(title,key==='events'?'Сегодня событий не найдено. Для конкретного времени занятость проверяется отдельно.':key==='mail'?'Здесь появятся письма, полученные в подключённый Gmail.':'Диалоги появятся после новых сообщений в разрешённых чатах.',textLink('Открыть раздел',route));
}

function overviewReplyState(status={},personalization={}){
  const emergencyKnown=typeof status.enabled==='boolean',emergencyEnabled=status.enabled===true;
  const timingKnown=personalization?.available===true&&personalization.ready===true&&typeof personalization.global?.timing_auto_enabled==='boolean';
  const timingEnabled=timingKnown&&personalization.global.timing_auto_enabled;
  if(!emergencyKnown)return {active:false,label:'Состояние не получено',description:'Откройте состояние бота для проверки. Включение автоответов пока не подтверждено.',control:'status'};
  if(!emergencyEnabled)return {active:false,label:'Автоответы на общей паузе',description:timingKnown&&!timingEnabled?'Также выключены в разделе «Скорость ответов». Снятие общей паузы само по себе не включит автоответы.':timingKnown?'Секретарь не отвечает людям. Снятие общей паузы разрешит ответы с сохранёнными настройками скорости.':'Секретарь не отвечает людям. Состояние скорости не получено; снятие общей паузы не изменяет её настройки.',control:'resume'};
  if(!timingKnown)return {active:false,label:'Скорость ответов не проверена',description:'Общая пауза снята, но разрешение автоответов в настройках скорости не подтверждено. Обновите экран или откройте «Скорость ответов».',control:'pause'};
  if(!timingEnabled)return {active:false,label:'Автоответы выключены',description:'Отключены в разделе «Скорость ответов». Общая пауза снята. Почта, календарь и управление остаются доступны.',control:'timing'};
  return {active:true,label:'Автоответы включены',description:'Свежая почта, сегодняшние встречи и личные диалоги загружаются ниже автоматически.',control:'pause'};
}
function renderOverview(data,personalization){
  const status=data.status||{},reply=overviewReplyState(status,personalization);
  const control=reply.control==='status'?linkButton('Проверить состояние','status','secondary'):reply.control==='timing'?linkButton('Открыть скорость ответов','timing','secondary'):actionButton(reply.control==='pause'?'Приостановить':'Снять общую паузу','secretary.set_enabled',{enabled:reply.control==='resume'},data.pause_revision??data.revision,{},'secondary');
  const hero=el('section',{class:'card reply-control '+(!reply.active?'paused':''),'aria-label':'Автоответы людям'},el('div',{},el('h2',{},reply.label),el('p',{class:'field-hint'},reply.active?'Секретарь может отвечать в разрешённых диалогах. Здесь можно поставить все автоответы на паузу.':reply.description)),control);
  replace(root,intro('Дела','Почта, встречи и ответы, которым нужно ваше внимание.','ЛИЧНЫЙ СЕКРЕТАРЬ'),hero,
    personalViews().overviewApprovalCard(data.approvals),
    el('div',{class:'quick-grid home-actions'},quick('Почта','Все письма','✉','mail'),quick('Календарь','Встречи и планы','▦','calendar'),quick('Диалоги','Ответы и паузы','◯','dialogs')),
    el('div',{class:'grid-main'},card('Сегодня','▦',list(rows(data.events).slice(0,3),eventRow,overviewEmpty(data,'events','На сегодня без событий','calendar')),textLink('Календарь →','calendar')),
      card('Свежая почта','✉',[data.counts_meta?.mail?.status==='error'&&rows(data.mail).length>0&&notice('Показаны сохранённые письма: свежую проверку завершить не удалось.','warn'),list(rows(data.mail).slice(0,3),mailRow,overviewEmpty(data,'mail','Писем пока нет','mail'))],textLink('Все письма →','mail'))),
    el('details',{class:'details-disclosure'},el('summary',{},'Настройки ответов и последние диалоги'),personalViews().overviewStealthCard(personalization,status.enabled),
      card('Диалоги','◯',list(rows(data.dialogs).slice(0,3),dialogRow,overviewEmpty(data,'dialogs','Диалогов пока нет','dialogs')),textLink('Все диалоги →','dialogs'))),
    el('div',{class:'button-group desk-secondary'},linkButton('Поиск по всему приложению','search','quiet'),linkButton('Учебные чаты','academic','quiet')));
}
function renderDialogs(data,view='all'){
  const gen=state.generation;let page=data,currentView=view,query=String(data.search||''),request=0,timer;
  const listBox=el('div'),pager=el('div',{class:'bottom-actions'}),count=pill('','neutral');
  const search=el('input',{type:'search',value:query,placeholder:'Имя, ник или @username',autocomplete:'off',maxlength:100,'aria-label':'Поиск по имени, нику или тегу'});
  const clear=actionButton('Очистить список','dialogs.hide',{},data.revision,{confirmation:['Очистить список диалогов?','Диалоги исчезнут из общего списка и выбора Grok. Переписка, память и настройки сохранятся.','Очистить список']},'secondary small');
  const refreshList=()=>{
    const items=rows(page.items);count.textContent=Number.isInteger(page.total)?`${page.total} найдено`:`${items.length} в списке`;
    listBox.replaceChildren(list(items,dialogRow,empty('Диалогов не найдено','Попробуйте часть имени или @тега. Поиск охватывает все видимые диалоги, а не только эту страницу.')));
    clear.hidden=Boolean(query)||currentView==='active';
    pager.replaceChildren(...[
      (page.offset||0)>0&&button('← Предыдущие',()=>loadPage(Math.max(0,(page.offset||0)-20)),'secondary'),
      page.has_more&&button('Следующие →',()=>loadPage((page.offset||0)+items.length),'secondary')
    ].filter(Boolean));
  };
  const loadPage=async(offset=0)=>{
    const ticket=++request;query=search.value.trim();count.textContent='Поиск…';listBox.setAttribute('aria-busy','true');
    try{
      const result=await state.client.get('/dialogs?view='+currentView+'&search='+encodeURIComponent(query)+'&offset='+offset,state.controller?.signal);
      if(!current(gen)||ticket!==request)return;page=result;refreshList();
    }catch(error){if(current(gen)&&ticket===request){count.textContent='Не удалось найти';requestError(error,listBox);}}
    finally{if(ticket===request)listBox.setAttribute('aria-busy','false');}
  };
  search.addEventListener('input',()=>{clearTimeout(timer);request++;timer=setTimeout(()=>{if(current(gen))void loadPage();},250);});
  search.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();clearTimeout(timer);void loadPage();}});
  const filters=el('div',{class:'filters',role:'group','aria-label':'Фильтр диалогов'});
  for(const [value,label] of [['all','Все диалоги'],['active','Активный Grok']]){
    const control=button(label,()=>{currentView=value;for(const node of filters.children)node.setAttribute('aria-pressed',String(node===control));clearTimeout(timer);void loadPage();},'',{class:'filter','aria-pressed':String(view===value)});filters.append(control);
  }
  const exact=button('Найти скрытый по @тегу',async()=>{
    const value=search.value.trim();if(!/^@?[A-Za-z0-9_]{1,32}$/.test(value)){toast('Для скрытого диалога введите точный @тег человека.');return;}
    const ticket=++request;exact.disabled=true;
    try{const found=await state.client.get('/dialogs?query='+encodeURIComponent(value),state.controller?.signal);if(current(gen)&&ticket===request){query=value;page={...found,total:rows(found.items).length};refreshList();}}
    catch(error){if(current(gen)&&ticket===request)requestError(error,listBox);}finally{exact.disabled=false;}
  },'quiet');
  refreshList();
  replace(root,intro('Диалоги','Найдите человека по имени, нику или Telegram-тегу.','ОБЩЕНИЕ',data.can_clear===false?[]:[clear]),
    el('div',{class:'toolbar'},filters,el('div',{class:'search'},search),count),card('',null,listBox),pager,
    data.can_restore&&card('Скрытые диалоги','◯',[el('p',{class:'field-hint'},'Очистка скрывает список, но не удаляет историю. Известный скрытый диалог можно найти по точному @тегу.'),el('div',{class:'button-group'},exact,actionButton('Вернуть скрытые диалоги','dialogs.restore',{},data.revision,{},'secondary'))]));
}

function renderDialog(data){
  const item=data.dialog;if(!item){replace(root,intro('Диалог недоступен','Откройте обновлённый список.'),linkButton('К диалогам','dialogs','quiet'));return;}
  const revision=item.control_revision??item.revision??data.revision;const dataRevision=item.revision??data.revision;const hasGrok=item.grok_style&&item.grok_style!=='normal'&&timeLeft(item.grok_expires_at)!=='Завершён';
  const picker=modelPicker(item.model||'auto',(model,event)=>mutate(event.currentTarget,'dialog.set_model',{id:item.id,model},revision),'Общая');
  const context=trackedArea(item.context||'',800,'Что секретарю важно знать об этом человеке?');
  const saveContext=actionButton('Сохранить справку','dialog.context_save',()=>({id:item.id,text:context.value}),revision,{},'');
  const clearContext=actionButton('Удалить справку','dialog.context_clear',{id:item.id},revision,{confirmation:['Удалить справку собеседника?','Секретарь перестанет учитывать этот текст. Общая справка останется.','Удалить',true]},'danger');
  const modeCard=card('Ответы в диалоге','◯',[
    el('div',{class:'setting-row'},el('div',{},el('h3',{},'Мой стиль с этим человеком'),el('p',{},'Манера ответа, учебные ситуации, ручные режимы флирта и стёба.')),linkButton('Настроить стиль','personalization/'+encodeURIComponent(item.id),'quiet')),
    el('div',{class:'setting-row'},el('div',{},el('h3',{},'Личная информация'),el('p',{},'Категория человека и точный список фактов, которые ему разрешено сообщать.')),linkButton('Доступ к информации','privacy/'+encodeURIComponent(item.privacy_id||item.id),'quiet')),
    el('div',{class:'setting-row'},el('div',{},el('h3',{},'Скорость ответа'),el('p',{},'Отдельно: ожидание вашего ответа и сбор серии сообщений.')),linkButton('Настроить время','timing/'+encodeURIComponent(item.id),'quiet')),
    available('files')&&el('div',{class:'setting-row'},el('div',{},el('h3',{},'Файлы в переписке'),el('p',{},'Сохранённые вложения только этого диалога.')),linkButton('Файлы этого диалога','files/dialog/'+encodeURIComponent(item.id),'quiet')),
    el('div',{class:'setting-row'},el('div',{},el('h3',{},'Автоответы'),el('p',{},'Отключение действует только на этого человека.')),actionButton(item.excluded?'Включить ответы':'Выключить ответы','dialog.set_excluded',{id:item.id,excluded:!item.excluded},revision,{},item.excluded?'green':'secondary')),
    el('div',{class:'setting-row'},el('div',{},el('h3',{},'Модель'),el('p',{},dialogModelHint(item))),picker),
    Boolean(item.paused_until)&&timeLeft(item.paused_until)!=='Завершён'&&notice('После вашей реплики автоответы приостановлены. Осталось '+timeLeft(item.paused_until)+'. Новые входящие не сохраняются и не обрабатываются, в том числе Grok. Отложенного ответа на них не будет.','warn')]);
  let selected=hasGrok?item.grok_style:'mock';const styleBox=el('div',{class:'grok-styles'});
  const styles=STYLES.map(style=>el('button',{type:'button',class:'choice-card','aria-pressed':String(selected===style.id),onClick:()=>{selected=style.id;styles.forEach((node,index)=>node.setAttribute('aria-pressed',String(STYLES[index].id===selected)));}},el('h3',{},style.name),el('p',{},style.description)));styleBox.append(...styles);
  const startGrok=button(hasGrok?'Изменить на 20 минут':'Включить на 20 минут',()=>mutate(startGrok,'dialog.grok_start',{id:item.id,style:selected},revision,{confirmation:['Включить Grok для этого человека?',`${styleName(selected)} — только для ${item.name||item.username||'выбранного человека'}, на 20 минут. Пауза после вашей реплики сохраняется. Вы сможете выключить режим раньше.`,'Включить']}),'quiet');
  const grokCard=available('grok')?card('Grok','✧',[hasGrok&&notice(`Сейчас: ${styleName(item.grok_style)}. Осталось ${timeLeft(item.grok_expires_at)}.`,'warn'),styleBox,el('p',{class:'field-hint'},'Использует настройки скорости этого диалога. Подготовка ответа и сеть требуют времени.'),el('div',{class:'bottom-actions'},startGrok,hasGrok&&actionButton('Выключить Grok','dialog.grok_stop',{id:item.id},revision,{},'secondary'))]):unavailable('Grok пока не подключён. Обычная модель продолжает работать.');
  const exportButton=actionButton('Скачать TXT','dialog.export',{id:item.id},dataRevision,{refresh:false,onResult:result=>{if(result.text)downloadText(result.text,result.filename);toast(result.message||'Текст подготовлен для скачивания.');}},'quiet');
  const entries=recentMemory(item);const memoryState=item.memory_status==='ready'?'Память доступна':item.memory_status==='empty'?'Память пока пуста':'Сохранённая память';
  const history=entries.length?el('details',{class:'details-disclosure memory-disclosure'},el('summary',{},`Последние записи · ${entries.length}`),list(entries,entry=>el('div',{class:'memory-entry'},el('div',{class:'row-meta'},el('strong',{},({human:'Собеседник',owner:'Вы',assistant:'Секретарь'})[entry.role]||'Запись'),entry.voice===true&&pill('Расшифровка речи','neutral')),el('p',{class:'body-text'},entry.text)))):el('p',{class:'field-hint'},'В этом фрагменте памяти пока нет записей.');
  replace(root,intro(item.name||item.username||'Собеседник',item.username?'@'+String(item.username).replace(/^@/,''):'Отдельные настройки диалога.','ДИАЛОГ'),modeCard,grokCard,
    card('Справка собеседника','◈',[field('Контекст для ответов этому человеку',context,'До 800 символов. Общая справка для ответов людям добавляется отдельно.'),el('div',{class:'form-actions'},item.context&&clearContext,saveContext)]),
    card('Память и история','≡',[pill(memoryState,item.memory_status==='ready'?'green':'neutral'),el('p',{class:'body-text memory-summary'},item.memory||'Краткая сводка пока не сформирована.'),el('p',{class:'field-hint'},`Сохранено сообщений: ${Number.isInteger(item.message_count)?item.message_count:'—'}. Для ответа секретарь учитывает до 70 предыдущих реплик, включая ваши сообщения и расшифровки голосовых и видеокружков.`),history,el('p',{class:'field-hint'},'Здесь показан фрагмент сохранённой памяти. TXT содержит доступные записи, а не всю историю Telegram.'),el('div',{class:'bottom-actions'},available('export')&&exportButton,
      actionButton('Очистить память','dialog.memory_clear',{id:item.id},dataRevision,{confirmation:['Очистить память этого диалога?','Сохранённая память будет очищена. Явно заданная справка останется. Это действие нельзя отменить.','Очистить',true]},'danger'))]));
}

function renderMail(data,source='all'){
  state.mailSource=source;state.mailRead=(state.mailRead||0)+1;
  const listBox=el('div');const filtered=rows(data.items).filter(item=>source==='all'||item.source===source);
  listBox.replaceChildren(list(filtered,mailRow,empty('Писем пока нет','Пересылка показывает только письма, которые действительно поступили в подключённый Gmail. Нажмите «Проверить почту», чтобы обновить список.')));
  const filters=el('div',{class:'filters',role:'group','aria-label':'Источник писем'},Object.entries(SOURCE_NAMES).map(([id,label])=>button(label,async()=>{const gen=state.generation,ticket=++state.mailRead;try{const result=await state.client.get('/mail?source='+id,state.controller?.signal);if(current(gen)&&ticket===state.mailRead)renderMail(result,id);}catch(error){requestError(error);}},'',{'class':'filter','aria-pressed':String(source===id)})));
  const refresh=actionButton('Проверить почту','mail.refresh',{source},data.revision,{refresh:false,onResult:async result=>{if(state.mailSource!==source)return;toast(result.status==='error'?'Показаны сохранённые письма':result.message||'Почта обновлена');if(Array.isArray(result.items)){renderMail(result,source);return;}const gen=state.generation;const updated=await state.client.get('/mail?source='+source);if(current(gen))renderMail(updated,source);}},'quiet');
  replace(root,intro('Почта','Три ящика в одном месте. Сводка письма — только по вашему запросу.','ВАЖНОЕ ВО ВХОДЯЩИХ',[refresh]),
    el('div',{class:'toolbar'},filters,el('span',{class:'small-muted'},data.checked_at?'Проверка почты: '+dateTime(data.checked_at):data.status==='error'?'Свежая проверка недоступна':'Почта ещё не проверена')),
    data.note&&notice(data.note,data.status==='error'?'warn':''),card('',null,listBox),
    card('Подключённые ящики','↗',connectionCards(rows(data.sources).length?data.sources:state.bootstrap.connections||[])),
    notice('Письма из Яндекса и университета хранятся в своих папках Gmail и не смешиваются с основными входящими. Старые письма в исходном ящике не пересылаются автоматически.'));
}
function connectionCards(items){return el('div',{class:'connection-list'},rows(items).map(item=>el('div',{class:'connection-card'},el('h3',{},item.name||SOURCE_NAMES[item.id]||'Подключение'),item.address&&el('p',{},item.address),pill(connectionName(item.status),item.status==='ready'?'green':'amber'))));}
function renderMailDetail(data){
  const item=data.mail;if(!item){replace(root,intro('Письмо недоступно','Обновите список писем.'),linkButton('К почте','mail','quiet'));return;}
  const summaryBox=el('div');const summarize=actionButton('Сделать сводку','mail.summarize',{id:item.id},data.revision,{refresh:false,onResult:result=>{if(typeof result.summary!=='string'||!result.summary.trim())throw new ApiError('unknown','Сводка не получена.');summaryBox.replaceChildren(el('div',{class:'summary-box'},el('h3',{},'✧ Коротко о письме'),el('p',{},result.summary),el('p',{class:'field-hint'},'Сводку подготовил ИИ. Важные детали сверяйте с текстом письма.')));}},'quiet');
  replace(root,intro('Письмо','Текст доступен только в вашем личном пространстве.','ПОЧТА'),card('',null,[pill(SOURCE_NAMES[item.source]||'Почта','green'),el('h2',{class:'detail-title',style:null},item.subject||'Без темы'),
    metadata([['От кого',item.sender],['Кому',item.recipient],['Получено',dateTime(item.received_at)],['Вложения',item.attachments_count?`${item.attachments_count} · откройте в почтовом приложении`:null]]),
    available('mail_summary')&&el('div',{class:'inline-actions'},summarize,el('span',{class:'small-muted'},'Текст будет передан AI-провайдеру только после нажатия.')),
    summaryBox,el('div',{class:'divider'}),el('div',{class:'body-text'},item.body||'Текст письма пока недоступен. Если это HTML-письмо или вложение, откройте оригинал в почтовом приложении.'),item.truncated&&notice('Показана доступная часть длинного письма. Полный оригинал можно прочитать в почтовом приложении.','warn'),
    available('mail_summary')&&notice('Вложения не отправляются ИИ. Письма с распознанными данными входа также не передаются на обработку.')]));
}

function renderCalendar(data){
  const events=rows(data.events),proposals=rows(data.proposals),view=data.view==='week'?'week':'today';
  const title=view==='today'?'Сегодня':'Ближайшие 7 дней';
  const filters=el('div',{class:'filters',role:'group','aria-label':'Период календаря'},[['today','Сегодня'],['week','7 дней']].map(([value,label])=>button(label,()=>navigate(value==='week'?'calendar/week':'calendar'),'',{class:'filter','aria-pressed':String(view===value)})));
  const proposalRows=proposals.map((item,index)=>el('li',{class:'list-item'},el('div',{class:'row-link'},el('div',{class:'avatar green','aria-hidden':'true'},String(index+1)),el('div',{class:'row-content'},el('span',{class:'row-title'},item.title||'Предложение встречи'),el('p',{class:'row-meta'},eventWhen(item)),pill(item.status==='created'?'Добавлено':item.status==='unknown'?'Нужно проверить':'Ждёт подтверждения',item.status==='created'?'green':'amber'),item.duration_proposed===true&&pill('30 минут предложены автоматически','amber')),button('Открыть',()=>renderCalendarProposal(item),'quiet small'))));
  replace(root,intro('Календарь',view==='today'?'Весь сегодняшний день — включая уже прошедшие события. Время московское.':'События с начала сегодняшнего дня на 7 дней. Время московское.','МЕСТО ДЛЯ ПЛАНОВ',available('calendar_create')?[linkButton('＋ Добавить встречу','calendar/new','')]:[]),
    el('div',{class:'toolbar'},filters,data.date&&pill(formatDate(data.date,{time:false}),'neutral')),
    Boolean(data.limited)&&notice('Показана только часть событий: достигнут предел выдачи календаря. По этому списку нельзя считать оставшееся время свободным.','warn'),
    card(title,'▦',list(events,eventRow,empty('Событий в этом списке нет','Для проверки конкретного времени секретарь отдельно проверяет занятость. Пустой список не гарантирует, что время свободно.',available('calendar_create')?textLink('Добавить встречу','calendar/new'):null))),
    card('Предложения встреч','◷',proposals.length?el('ul',{class:'list'},proposalRows):empty('Новых предложений нет','Секретарь соберёт детали у собеседника и попросит ваше подтверждение.')),
    notice('Людям сообщается только, свободны ли вы в предложенное время. Названия событий, места и причины занятости остаются личными.'));
}
function renderCalendarEvent(data,id){
  const item=data.event||rows(data.events).find(event=>event.id===id);
  if(!item){replace(root,intro('Событие недоступно','Обновите календарь, чтобы посмотреть актуальные события.'),linkButton('К календарю','calendar','quiet'));return;}
  replace(root,intro('Событие','Детали доступны только вам. Время указано по Москве.','КАЛЕНДАРЬ'),card('',null,[pill(item.all_day?'Весь день':'Встреча','green'),el('h2',{class:'detail-title'},item.title||'Без названия'),
    metadata(item.all_day?[['Даты',allDayRange(item)],['Часовой пояс','Москва · UTC+3'],['Место',item.location||'Не указано']]:[['Начало',dateTime(item.start)],['Окончание',dateTime(item.end)],['Часовой пояс','Москва · UTC+3'],['Место',item.location||'Не указано']]),
    el('div',{class:'divider'}),el('h3',{},'Описание'),el('p',{class:'body-text event-description'},item.description||'Описание не добавлено.'),el('div',{class:'bottom-actions'},linkButton('К календарю','calendar','quiet'))]));
}
function renderCalendarNew(draft=null){
  disposeVoice();
  if(!available('calendar_create')){replace(root,intro('Новая встреча',''),unavailable());return;}
  const input=trackedArea('',1800,'Например: завтра встреча с Анной с 15:00 до 16:00, в офисе');
  const resultBox=el('div');
  const prepare=actionButton('Проверить встречу','calendar.prepare',()=>({text:input.value.trim(),...(draft?.id?{draft_id:draft.id}:{})}),draft?.revision,{refresh:false,onResult:result=>{state.dirty=false;if(!result.draft)throw new ApiError('unknown','Не удалось подготовить встречу.');if(result.draft.status==='needs_details')renderCalendarNew(result.draft);else renderCalendarProposal(result.draft);}},'');
  guardTextAction(prepare,input,1800,'Добавьте описание встречи.');
  replace(root,intro('Новая встреча','Сначала проверим детали и занятость, затем спросим ваше подтверждение.','КАЛЕНДАРЬ'),card('Расскажите о событии','＋',[
    draft?.question&&notice(draft.question),field('Название, дата и время',input,'Укажите начало, длительность и при необходимости место. По умолчанию используется время Москвы.'),
    voiceFor(input,'calendar_draft',1800),el('div',{class:'form-actions'},linkButton('Назад','calendar'),prepare),resultBox]));
}
function renderCalendarProposal(item){
  disposeVoice();
  state.route='calendar/preview';history.replaceState(null,'','#calendar/preview');renderNavigation(state.route);
  const canConfirm=item.availability==='free'&&item.status==='awaiting';
  const durationNotice=proposedDurationNotice(item);
  const resultBox=el('div');
  const confirmButton=actionButton('Подтвердить запись','calendar.confirm',{id:item.id},item.revision,{refresh:false,confirmation:['Записать встречу в календарь?',`${item.title||'Встреча'}\n${eventWhen(item)} · Москва\n\n${durationNotice?durationNotice+'\n\n':''}Событие появится в вашем календаре. Приглашения участникам не отправляются.`,'Записать'],onResult:result=>{
    const good=result.status==='created';resultBox.replaceChildren(notice(result.message||(good?'Событие добавлено в ваш Google Календарь.':'Результат нужно проверить в календаре.'),good?'':'warn'),linkButton('Посмотреть календарь','calendar','quiet'));confirmButton.remove();reject.remove();
  }},'');
  const reject=actionButton('Отклонить предложение','calendar.reject',{id:item.id},item.revision,{confirmation:['Отклонить предложение?','Встреча не будет записана в календарь.','Отклонить'],refresh:false,onResult:result=>{toast(result.message||'Предложение отклонено');navigate('calendar',{force:true});}},'secondary');
  replace(root,intro('Проверьте встречу','Запись появится только после вашего подтверждения.','КАЛЕНДАРЬ'),card(item.title||'Встреча','▦',[
    metadata([['Когда',eventWhen(item)],['Часовой пояс','Москва · UTC+3'],['Место',item.location],['Описание',item.description]]),
    durationNotice&&notice(durationNotice,'warn'),
    notice(item.status==='created'?'Встреча уже добавлена.':item.status==='unknown'?'Предыдущая запись не подтверждена. Проверьте календарь; повторная запись не выполняется.':item.availability==='free'?'В это время вы потенциально свободны. Занятость будет проверена ещё раз перед записью.':item.availability==='busy'?'В это время уже есть событие. Выберите другой интервал.':'Не удалось подтвердить занятость. Сейчас запись недоступна.',canConfirm?'':'warn'),
    el('div',{class:'form-actions'},linkButton('К календарю','calendar'),item.status==='awaiting'&&reject,canConfirm&&confirmButton),resultBox]));
}

function appearanceCard(){
  const hint=el('p',{class:'field-hint'},'Системная следует теме Telegram. Выбор хранится только на этом устройстве; письма и переписка в браузере не сохраняются.');
  const picker=el('div',{class:'segmented appearance-picker',role:'group','aria-label':'Тема приложения'});
  for(const [value,label]of [['system','Системная'],['light','Светлая'],['dark','Тёмная']]){
    const choice=button(label,()=>{state.theme=value;const saved=saveThemePreference(appearanceStorage,value);updateTelegramTheme();for(const item of picker.children)item.setAttribute('aria-pressed',String(item===choice));if(!saved)hint.textContent='Тема применена до закрытия приложения. Сохранение настроек в этом браузере недоступно.';},'',{'aria-pressed':String(state.theme===value)});
    picker.append(choice);
  }
  return card('Оформление','◐',[el('p',{class:'small-muted'},'Спокойные зелёные оттенки днём и мягкая тёмно-зелёная тема ночью.'),picker,hint]);
}
function replyTimingRows(data){
  const duration=value=>Number.isInteger(value)&&value>=0?(value===0?'Без ожидания':value%60===0?`${value/60} мин`:`${value} сек`):'Не получено';
  const stealth=data.stealth_only===true||data.global_stealth===true;
  if(data.wait_for_owner===true)return [
    ['Ждать моего ответа',duration(stealth?data.stealth_wait_seconds:data.normal_wait_seconds),'От первого сообщения без вашего ответа. Ваша реплика отменяет автоответ.'],
    ['После моей реплики',duration(stealth?data.stealth_owner_pause_seconds:data.normal_owner_pause_seconds),'В течение паузы бот не сохраняет и не обрабатывает новые входящие. После её окончания ждёт новое сообщение. Ваша реплика сохраняется в истории. Ноль снимает паузу, но не возвращает пропущенные сообщения.'],
    ['Сбор входящих',duration(data.reply_delay_seconds),'От последнего сообщения собеседника. Готовый ответ отправляется без отдельной задержки.']];
  return [['Пауза после вашей реплики',duration(data.owner_pause_seconds),'После вашей ручной реплики секретарь не отвечает на входящие во время паузы и не возвращается к ним позже.'],
    ['Сбор серии сообщений',duration(data.reply_delay_seconds),'Короткие сообщения объединяются перед ответом. Grok пропускает это ожидание.']];
}
function businessCostNotice(usage){
  const alert=usage?.business_alert;if(alert?.exceeded!==true)return null;
  const caveat=alert.price_unknown||alert.unknown_usage_calls>0?' Часть цен или токенов неизвестна; фактическая сумма может быть выше.':'';
  return notice('Расход автоответов сегодня превысил ориентир $1. Это уведомление, ответы не отключены.'+caveat,'warn');
}
function settingsGroup(title,description,...children){
  return el('details',{class:'card settings-group'},el('summary',{},el('strong',{},title),el('span',{class:'field-hint'},description)),el('div',{class:'settings-group-content'},children));
}
function claudeBudgetCard(value){
  if(!value)return null;
  const money=amount=>'$'+amount.toFixed(2);
  if(value.hard_limit===false&&value.unavailable!==true&&value.available!==false&&value.remaining_usd===null&&
    /^\d{4}-(0[1-9]|1[0-2])$/.test(value.period)&&Number.isSafeInteger(value.unresolved_calls)&&value.unresolved_calls>=0&&
    Number.isFinite(value.spent_usd)&&value.spent_usd>=0&&Number.isFinite(value.reserved_usd)&&value.reserved_usd>=0)
    return card('Расход Claude','◫',[el('p',{},`Учтено за ${value.period}: ${money(value.spent_usd)}`),
      el('p',{class:'field-hint'},'Месячный лимит расходов на текстовые ответы выключен.'),
      value.unresolved_calls>0&&el('p',{class:'field-hint'},`Ожидают окончательного учёта: ${value.unresolved_calls}.`)]);
  const valid=value.unavailable!==true&&value.available!==false&&value.hard_limit===true&&
    ['base_usd','limit_usd','spent_usd','reserved_usd','remaining_usd'].every(key=>typeof value[key]==='number'&&Number.isFinite(value[key])&&value[key]>=0)&&
    value.base_usd>0&&value.base_usd<=value.limit_usd&&value.remaining_usd<=value.limit_usd&&
    typeof value.reserve_in_use==='boolean'&&Number.isSafeInteger(value.unresolved_calls)&&value.unresolved_calls>=0&&
    typeof value.period==='string'&&/^\d{4}-(0[1-9]|1[0-2])$/.test(value.period);
  if(!valid)return card('Бюджет Claude','◫',notice('Состояние бюджета Claude не удалось подтвердить. Остаток неизвестен; обновите данные.','warn'));
  const rows=[['Учтённый расход',value.spent_usd],['Удержано для запросов',value.reserved_usd],['Доступно с учётом удержаний',value.remaining_usd]];
  return card('Бюджет Claude','◫',[
    el('p',{class:'field-hint'},`Основной бюджет ${money(value.base_usd)} + резерв ${money(value.limit_usd-value.base_usd)}. Общий предел ${money(value.limit_usd)}.`),
    el('p',{class:'field-hint'},`Период: ${value.period} · календарный месяц UTC.`),
    value.reserve_in_use&&notice('Основной бюджет занят: используется резерв. Удержанные суммы тоже учитываются в пределе.','warn'),
    rows.map(([label,amount])=>el('div',{class:'setting-row'},el('div',{},el('h3',{},label)),el('strong',{},money(amount)))),
    value.remaining_usd===0&&notice('Доступный остаток исчерпан. Новые запросы Claude остановлены.','warn'),
    el('p',{class:'field-hint'},`Вызовов с неокончательным учётом: ${value.unresolved_calls}. Удержание — временный максимум, а не подтверждённое списание. Неопределённые суммы сохраняются до сверки.`),
    el('p',{class:'field-hint'},'Учёт только этого бота, без других приложений, налогов и прежних списаний. Это локальный расчёт, не остаток кредита в аккаунте Claude. Новый запрос может не пройти, если его максимальный резерв больше остатка.')]);
}
function renderSettings(data){
  const routes=data.reply_models||{};
  const modelRow=(scope,label,value,description)=>el('div',{class:'setting-row'},el('div',{},el('h3',{},label),el('p',{},description)),
    el('div',{class:'segmented',role:'group','aria-label':label},MODELS.map(item=>button(replyModelName(routes[item.id],item.name),
      event=>mutate(event.currentTarget,'settings.set_model',{scope,model:item.id},data.revision),'',{'aria-pressed':String((value||'auto')===item.id)}))));
  const efforts=[['auto','По умолчанию для модели'],['low','Низкий'],['medium','Средний'],['high','Высокий'],['xhigh','Очень высокий'],['max','Максимальный']];
  const effort=data.reply_effort&&field('Глубина рассуждений',el('select',{
    onChange:event=>mutate(event.currentTarget,'settings.set_model',{scope:'effort',model:event.currentTarget.value},data.revision)},
    efforts.map(([id,label])=>el('option',{value:id,selected:id===data.reply_effort},label))),
    'Один выбор для текстовых ответов людям и для личного помощника. Более высокий уровень может увеличить время ответа и расход токенов.');
  replace(root,intro('Настройки','Откройте нужную группу. Остальные параметры не мешают работе.','ВАШ СЕКРЕТАРЬ'),
    settingsGroup('Ответы и поведение','Стиль, паузы, модели и расходы',
    el('div',{class:'button-group'},linkButton('Стиль ответов','personalization','secondary'),linkButton('Паузы и скорость','timing','secondary'),linkButton('Ответы на проверку','drafts','quiet')),
    card('Модели и ответы','✧',[modelRow('business','Ответы людям',data.model,'Общий выбор для диалогов с настройкой «Общая». В стелсе действует модель, выбранная в настройках стиля.'),modelRow('personal','Личный помощник',data.owner_model,'Режим по умолчанию для разговора с помощником.'),effort,
      replyTimingRows(data).map(([label,value,description])=>el('div',{class:'setting-row'},el('div',{},el('h3',{},label),el('p',{},description)),pill(value,'neutral')))]),
    claudeBudgetCard(data.usage?.claude_budget),
    data.usage&&card('OpenAI: оценка расходов','◫',[businessCostNotice(data.usage),
      data.usage.unavailable?notice('Оценку расходов сейчас не удалось загрузить. Обновите раздел.','warn'):
      el('div',{},el('strong',{class:'metric-value'},Number.isFinite(data.usage.estimated_usd)?'$'+data.usage.estimated_usd.toFixed(4):'Не получено'),el('p',{class:'field-hint'},`Учтённых вызовов всех провайдеров: ${data.usage.calls||0}${data.usage.since?' · с '+formatDate(data.usage.since,{time:false}):' · учёт начинается с новых запросов'}`)),
      el('p',{class:'field-hint'},'Сумма включает только OpenAI по известным тарифам Luna/Sol, не Claude. Картинки и видео остаются расходами OpenAI. Распознавание голоса и Grok показаны по вызовам без неподтверждённой цены. Это оценка, не счёт провайдера; прежние неучтённые запросы не восстановлены.'),
      data.usage.breakdown&&el('details',{},el('summary',{},'Все провайдеры: функции и ошибки'),
        el('p',{class:'field-hint'},'Сбор учебных сообщений, поиск и обновление манеры работают локально. Ошибка сети или отмена не гарантируют отсутствия списания.'),
        (data.usage.breakdown.kinds||[]).map(row=>el('p',{class:'field-hint'},
          `${({dialog:'Ответы',image:'Картинки',video:'Кадры видео',document:'Документы',owner_task:'Ваши задачи',mail:'Почта',summary:'Сводки',transcription:'Распознавание',grok:'Grok'})[row.kind]||'Другие'} · ${row.model}: ${row.calls} вызовов · ${{returned:'ответ получен',started:'исход неизвестен',error_or_uncertain:'ошибка или прерывание'}[row.state]||'неизвестно'} · вход ${row.input_tokens}, выход ${row.output_tokens}${row.usage_known<row.calls?' · часть токенов неизвестна':''}`))),
      linkButton('Выбрать модель стелса','personalization','quiet')])),
    settingsGroup('Информация и доступ','Учебные чаты, справки и разрешения людям',
    el('div',{class:'button-group'},linkButton('Учебные чаты и студенты','academic','secondary'),linkButton('Люди и категории','contacts','secondary'),state.bootstrap.capabilities?.privacy===true&&linkButton('Личные сведения и доступ','privacy','quiet')),
    card('Контекст','◈',[
      el('div',{class:'setting-row'},el('div',{},el('h3',{},'Мой личный контекст'),el('p',{},'Только для ваших AI-задач. В ответы другим людям не добавляется.')),linkButton('Открыть','context/personal','quiet small')),
      el('div',{class:'setting-row'},el('div',{},el('h3',{},'Общая справка для людей'),el('p',{},'Факты, которыми секретарь может пользоваться в ответах собеседникам.')),linkButton('Открыть','context/business','quiet small')),
      el('div',{class:'setting-row'},el('div',{},el('h3',{},'Справка собеседника'),el('p',{},'Отдельная информация для каждого человека, включая ответы Grok.')),linkButton('Выбрать диалог','dialogs','quiet small'))])),
    settingsGroup('Файлы и история','Библиотека, место на сервере и прежние переписки',
      el('div',{class:'button-group'},available('files')&&linkButton('Библиотека файлов','files','secondary'),linkButton('Выгрузки чатов','exports','secondary'),state.bootstrap.capabilities?.storage===true&&linkButton('Место и очистка','storage','secondary'),state.bootstrap.capabilities?.archive===true&&linkButton('Импорт переписки','archives','quiet'),linkButton('Сводки диалогов','summaries','quiet'))),
    settingsGroup('Приложение и подключения','Внешний вид, почта, уведомления и состояние',appearanceCard(),
    card('Подключения','↗',[connectionCards(data.connections||[]),notice('Подключение новых аккаунтов выполняется отдельно через защищённую авторизацию. Пароли и API-ключи в это окно вводить не нужно.')]),
    el('div',{class:'button-group'},linkButton('Уведомления','notifications','secondary'),linkButton('Состояние бота','status','secondary'),linkButton('Помощь','help','quiet')),homeScreenCard()));
}
function byteLabel(value){
  if(typeof value!=='number'||!Number.isFinite(value)||value<0)return 'Нет данных';
  if(value<1024)return `${Math.round(value)} Б`;
  const unit=value>=1024**3?'ГБ':value>=1024**2?'МБ':'КБ';const divisor=unit==='ГБ'?1024**3:unit==='МБ'?1024**2:1024;
  return `${new Intl.NumberFormat('ru-RU',{maximumFractionDigits:1}).format(value/divisor)} ${unit}`;
}
function fileState(item={}){
  return ({ready:'Файл доступен',registered:'Файл сохранён',stored:'Файл сохранён',extracted:'Текст прочитан',indexed:'Текст прочитан',text_ready:'Текст прочитан',text_only:'Только сохранённый текст',missing:'Оригинал недоступен',stale:'Источник изменён',deleted:'Оригинал удалён',unsupported:'Чтение формата пока не поддерживается',failed:'Прочитать не удалось',unavailable:'Временно недоступен'})[item.status]||'Состояние уточняется';
}
function fileSource(item={}){return ({telegram:'Telegram · сохранённый архив',gmail:'Gmail · вложение письма',public:'По указанной ссылке'})[item.source]||'Источник не подтверждён';}
function fileSources(data){
  const sources=rows(data.sources);
  return sources.length?el('div',{class:'file-sources'},sources.map(item=>el('div',{class:'row-meta'},el('span',{},item.title||'Источник'),pill(({ready:'Подключён',needs_selection:'Нужен выбор папки',not_connected:'Не подключён'})[item.status]||'Не проверен',item.status==='ready'?'green':'neutral')))):
    notice('Здесь показаны сохранённые вложения Telegram. Почта, диски и сайты появятся после отдельного подключения.');
}
function renderFiles(data,dialog=''){
  const gen=state.generation;let page=data,query=String(data.search||''),request=0,timer;
  if(data.request)state.fileRequest=data.request;
  const review=data.request;
  const requests=card('Запросы на файл','▤',review?[notice('Выбираете файл для '+review.recipient_name+': '+review.filename),button('Вся библиотека',()=>{delete state.fileRequest;navigate('files');},'secondary')]:rows(data.requests).map(item=>el('div',{class:'contact-detail'},el('strong',{},item.filename),el('p',{},item.recipient_name),button('Выбрать файл для отправки',()=>{state.fileRequest=item;state.fileSource='telegram';navigate('files');},'secondary'),actionButton('Отклонить запрос','file.request_reject',{review_id:item.id},0,{},'quiet'))));
  const source=dialog?'telegram':data.source==='gmail'||state.fileSource==='gmail'?'gmail':'telegram';state.fileSource=source;
  const connected=rows(data.sources).filter(item=>['telegram','gmail'].includes(item.id)&&item.status==='ready');
  const sources=connected.length?el('div',{class:'button-group',role:'group','aria-label':'Источник файлов'},connected.map(item=>button(item.id==='gmail'?'Gmail':'Telegram',()=>{if(item.id===source)return;state.fileSource=item.id;state.fileReturn='files';navigate('files');},item.id===source?'':'secondary',{'aria-pressed':item.id===source}))):null;
  const returnRoute=dialog?'files/dialog/'+encodeURIComponent(dialog):'files';
  const url=el('input',{type:'url',placeholder:'https://example.com/document.pdf',autocomplete:'off',maxlength:2048,'aria-label':'Прямая ссылка на файл'});
  function validUrl(){const value=url.value.trim();try{const parsed=new URL(value);return value.length<=2048&&parsed.protocol==='https:'&&!parsed.username&&!parsed.password&&!value.includes('?')&&!value.includes('#')&&(!parsed.port||parsed.port==='443');}catch{return false;}}
  const openUrl=button('Открыть файл по ссылке',async()=>{if(!validUrl()){toast('Нужна прямая HTTPS-ссылка без параметров и данных входа.');return;}
    await mutate(openUrl,'file.open_url',{url:url.value.trim()},0,{refresh:false,onResult:result=>{if(!result.id)throw new ApiError('unknown','Файл не получен.');state.dirty=false;state.fileReturn=returnRoute;navigate('files/'+encodeURIComponent(result.id));}});},'secondary');
  openUrl.disabled=true;url.addEventListener('input',()=>{state.dirty=Boolean(url.value);openUrl.disabled=!validUrl();});
  const search=el('input',{type:'search',value:query,placeholder:'Название или слова из прочитанного файла',autocomplete:'off',maxlength:100,'aria-label':'Поиск файлов'});
  const listBox=el('div'),count=el('p',{class:'small-muted',role:'status'});
  const previous=button('Предыдущая страница',()=>read(Math.max(0,(page.offset||0)-20)),'secondary');
  const next=button('Следующая страница',()=>read((page.offset||0)+20),'secondary');
  function paint(){
    const items=rows(page.items);count.textContent=items.length?`Показано ${items.length} · страница ${Math.floor((page.offset||0)/20)+1}`:'Ничего не найдено';
    previous.disabled=!(page.offset>0);next.disabled=page.has_more!==true;
    listBox.replaceChildren(list(items,item=>el('button',{class:'row-link',type:'button',onClick:()=>{state.fileReturn=returnRoute;navigate('files/'+encodeURIComponent(item.id));}},
      el('div',{class:'avatar','aria-hidden':'true'},'▤'),el('div',{class:'row-content'},el('span',{class:'row-title'},item.name||'Файл без названия'),
        el('div',{class:'row-meta'},el('span',{},byteLabel(item.size)),el('span',{},fileSource(item)),pill(fileState(item),item.can_send?'green':'neutral')),
        item.created_at&&el('p',{class:'field-hint'},formatDate(item.created_at)),item.preview&&el('p',{class:'row-preview'},item.preview)),el('span',{class:'chevron','aria-hidden':'true'},'›')),
      empty('Файлы не найдены',query?'Попробуйте часть названия. По содержимому находятся только уже прочитанные файлы.':'Здесь появятся доступные вложения, сохранённые секретарём. Это не полная история файлов Telegram.')));
  }
  async function read(offset=0){
    const ticket=++request;query=search.value.trim();count.textContent='Ищем файлы…';listBox.setAttribute('aria-busy','true');previous.disabled=next.disabled=true;
    try{const response=source==='gmail'?await state.client.action('file.gmail_search',{search:query},0):await state.client.get('/files?search='+encodeURIComponent(query)+'&offset='+offset+(dialog?'&dialog='+encodeURIComponent(dialog):'')+(review?'&request='+encodeURIComponent(review.id):''),state.controller?.signal);
      if(!current(gen)||ticket!==request)return;page=response;paint();
    }catch(error){if(current(gen)&&ticket===request&&error.name!=='AbortError'){count.textContent='Поиск не завершён';requestError(error,listBox);}}
    finally{if(current(gen)&&ticket===request){listBox.removeAttribute('aria-busy');previous.disabled=!(page.offset>0);next.disabled=page.has_more!==true;}}
  }
  search.addEventListener('input',()=>{clearTimeout(timer);timer=setTimeout(()=>{if(current(gen))void read(0);},250);});
  search.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();clearTimeout(timer);void read(0);}});
  replace(root,intro(dialog?'Файлы этого диалога':'Файлы','Найдите вложение, прочитайте его текст и проверьте отправку.','ЛИЧНАЯ БИБЛИОТЕКА'),sources,fileSources(data),(review||rows(data.requests).length>0)&&requests,data.note&&notice(data.note),
    card('Файл по ссылке','↗',[field('Ссылка',url,'Прямая HTTPS-ссылка без параметров, пароля и входа в аккаунт. До 8 МБ. Открывается только указанный файл; поиск по интернету не запускается.'),openUrl]),
    card('',null,[field('Поиск',search,source==='gmail'?'Поиск вложений в подключённой почте. ИИ этим действием не запускается.':'Поиск по сохранённому архиву и прочитанному тексту. ИИ этим действием не запускается.'),button('Найти',()=>read(0),'secondary'),count,listBox,el('div',{class:'form-actions'},previous,next)]),
    notice('Кнопка «Отправить файл» сразу отправляет файл выбранному человеку. Для Google Диска потребуется дополнительное подтверждение. Открытие карточки ничего не отправляет.'),
    el('div',{class:'button-group'},dialog&&linkButton('К диалогу','dialogs/'+encodeURIComponent(dialog),'secondary'),dialog&&linkButton('Все файлы','files','secondary'),linkButton('К настройкам','settings','secondary')));
  paint();
}
function renderFileDetail(data){
  const item=data.file,back=typeof state.fileReturn==='string'&&normalizedRoute(state.fileReturn).startsWith('files')?state.fileReturn:'files';
  if(!item?.id){replace(root,intro('Файл недоступен','Обновите список и выберите файл ещё раз.'),linkButton('К файлам',back));return;}
  const review=data.request;if(review)state.fileRequest=review;
  const gen=state.generation,people=rows(data.recipients);
  const browser=createDialogBrowser({el,button,field,notice,isCurrent:()=>current(gen),
    loadPage:filters=>state.client.get('/recipients?'+new URLSearchParams(filters),state.controller?.signal)},
    {initialPage:data.recipient_page||{recipients:people},onChange:()=>update()});
  const recipients=review?notice('Получатель запроса: '+review.recipient_name+'. Выберите файл и нажмите «Отправить».'):browser.node;
  const selectedRecipient=()=>review?{id:review.recipient_id,name:review.recipient_name}:browser.selected();
  const caption=trackedArea('',1000,'Необязательная подпись к файлу');
  const question=trackedArea('Кратко разбери содержание файла',1000,'Что нужно узнать из этого файла?');
  const analysisResult=el('div',{role:'status'});
  const analyze=button('Разобрать с помощником',async()=>{const value=question.value.trim();if(!value||value.length>1000){toast('Напишите вопрос до 1 000 символов.');return;}
    await mutate(analyze,'file.analyze',{id:item.id,question:value},data.revision,{refresh:false,onResult:result=>{
      analysisResult.replaceChildren(result.answer?el('div',{class:'result-text'},result.answer):notice(result.message||'Ответ не получен. Обновите карточку перед повтором.','warn'));
    }});},'secondary');
  const outcome=el('div',{role:'status'});let submitted=false;
  const needsConfirmation=item.requires_confirmation!==false;
  const send=button(needsConfirmation?'Проверить отправку':'Отправить файл',async()=>{
    const recipient=selectedRecipient();
    if(submitted||item.can_send!==true||!recipient){toast('Сначала выберите получателя.');return;}
    const body=caption.value.trim();if(body.length>1000){toast('Сократите подпись до 1 000 символов.');return;}
    const name=(recipient.name||'Собеседник')+(recipient.username?' (@'+String(recipient.username).replace(/^@/,'')+')':'');
    await mutate(send,'file.send',{id:item.id,recipient_id:recipient.id,caption:body,...(review?{review_id:review.id}:{})},data.revision,{refresh:false,
      confirmation:needsConfirmation?['Отправить выбранный файл?',`Получатель: ${name}\nФайл: ${item.name||'Без названия'} · ${byteLabel(item.size)}\nИсточник: ${fileSource(item)}\n${body?'Подпись: '+body:'Без подписи'}`,'Подтвердить и отправить']:undefined,
      onResult:result=>{submitted=true;state.dirty=false;delete state.fileRequest;recipients.disabled=caption.disabled=true;outcome.replaceChildren(notice(state.demo?'Демо: файл в Telegram не отправлялся.':result.delivery_state==='sent'?'Файл отправлен выбранному человеку.':'Доставка не подтверждена. Проверьте переписку с получателем; автоматического повтора нет.',result.delivery_state==='sent'?'':'warn'));}});
    if(send.disabled)submitted=true;
  },'');
  const update=()=>{state.dirty=true;send.disabled=submitted||!selectedRecipient()||item.can_send!==true;};
  send.disabled=!review||item.can_send!==true;
  replace(root,intro(item.name||'Файл без названия','Источник и содержимое доступны только вам.','ФАЙЛ'),
    card('Сведения о файле','▤',[metadata([['Источник',fileSource(item)],['Размер',byteLabel(item.size)],['Формат',item.mime_type||'Не определён'],['Состояние',fileState(item)]]),
      data.note&&notice(data.note),item.can_read===true&&actionButton('Прочитать текст','file.read',{id:item.id},data.revision,{},'secondary'),
      el('p',{class:'field-hint'},'Кнопка читает поддерживаемый документ на сервере и сохраняет извлечённый текст. ИИ и платное распознавание этим действием не запускаются.')]),
    card('Сохранённый текст','≡',[typeof item.text==='string'&&item.text?el('div',{class:'result-text'},item.text):empty('Текст пока недоступен',item.can_read?'Нажмите «Прочитать текст», чтобы извлечь содержимое.':'В этом формате чтение пока недоступно, либо оригинал уже не сохранён.'),item.truncated&&notice('Показана ограниченная часть содержимого. Не считайте её полным текстом документа.','warn')]),
    item.can_read===true&&typeof item.text==='string'&&item.text.trim()&&card('Разбор документа','✧',[field('Ваш вопрос',question,'До 1 000 символов'),notice('Платный запрос к ИИ запускается только этой кнопкой. Модели будут переданы ваш вопрос и до 8 000 символов текста файла. Ответ увидите только вы.'),analyze,analysisResult]),
    item.can_send===true?card('Отправить человеку','↗',[notice(needsConfirmation?'Для Google Drive или неустановленного источника требуется подтверждение. Выберите точного получателя.':'Выберите точного получателя. Кнопка «Отправить файл» сразу передаст ему этот файл и подпись.'),field('Получатель',recipients),!review&&!people.length&&notice('Нет доступных получателей. Откройте список диалогов и проверьте разрешения.','warn'),field('Подпись',caption,'Необязательно · до 1 000 символов'),el('div',{class:'form-actions'},linkButton('К файлам',back,'secondary'),send),outcome]):notice('Отправка оригинала недоступна. Сохранённый текст не будет выдан за исходный файл.'),
    item.can_send!==true&&linkButton('К файлам',back,'secondary'));
}
function resourceMetric(title,value){
  const used=value?.used_bytes,total=value?.total_bytes;const valid=Number.isFinite(used)&&used>=0&&Number.isFinite(total)&&total>0;
  return el('div',{class:'metric-card'},el('h3',{},title),el('p',{class:'metric-value'},byteLabel(used)),el('p',{class:'small-muted'},Number.isFinite(total)?`из ${byteLabel(total)}`:'Общий объём не получен'),
    valid&&el('progress',{class:'meter',value:Math.min(total,used),max:total,'aria-label':title+': '+byteLabel(used)+' из '+byteLabel(total)}),
    value?.scope&&el('p',{class:'field-hint'},value.scope==='container'?'Память приложения в контейнере':'Память сервера'));
}
function renderStorage(data){
  const kinds={report:'Отчёт',reports:'Отчёт',archive:'Архив',archives:'Архив',export:'Выгрузка',temp:'Временный файл',temporary:'Временный файл',media:'Медиафайл'};
  const files=list(rows(data.items),item=>el('div',{class:'storage-file'},el('span',{class:'section-marker','aria-hidden':'true'},'▤'),el('div',{class:'row-content'},el('span',{class:'row-title'},item.name||'Файл'),el('div',{class:'row-meta'},pill(kinds[item.kind]||'Файл','neutral'),el('span',{},byteLabel(item.bytes)),item.created_at&&el('span',{},typeof item.created_at==='number'?journalDate(item.created_at):dateTime(item.created_at)))),
    item.can_delete===true&&actionButton('Удалить','storage.delete',{id:item.id},data.revision,{confirmation:['Удалить выбранный файл?',`«${item.name||'Файл'}» · ${byteLabel(item.bytes)}. Это действие нельзя отменить.`,'Удалить файл',true]},'danger small')),empty('Файлов для очистки нет','Здесь будут сохранённые отчёты и доступные для удаления временные файлы.'));
  const exports=data.exports;
  const snapshots=exports?.available===true?[
    metadata([['Текст сообщений',byteLabel(exports.source_bytes)],['Временные копии выгрузок',byteLabel(exports.copy_bytes)],['База выгрузок на диске',byteLabel(exports.database_bytes)],['Можно переиспользовать внутри базы',byteLabel(exports.reusable_bytes)]]),
    list(rows(exports.items),item=>el('div',{class:'storage-file'},
      el('div',{class:'row-content'},el('span',{class:'row-title'},item.name),
        el('div',{class:'row-meta'},journalDate(item.created_at),pill(exportStatus(item).label,'neutral')),
        el('p',{class:'field-hint'},`Частей: ${item.parts} · Копия на сервере: ${byteLabel(item.bytes)}`)),
      item.id&&actionButton('Удалить копию','storage.delete',{id:item.id},data.revision,
        {confirmation:['Удалить копию выгрузки?',`${item.name} · ${journalDate(item.created_at)} · ${byteLabel(item.bytes)}. История чата останется доступна.`,'Удалить копию',true]},'danger small')),
      empty('Выгрузок пока нет','Здесь появятся размеры и даты запрошенных выгрузок.')),
    el('div',{class:'button-group'},
      exports.offset>0&&linkButton('Предыдущие','storage/'+Math.max(0,exports.offset-20),'quiet'),
      Number.isInteger(exports.next_offset)&&linkButton('Следующие','storage/'+exports.next_offset,'quiet')),
    el('p',{class:'field-hint'},'После подтверждённой доставки временная копия освобождается автоматически. Освободившееся место база может занять следующей выгрузкой.')
  ]:[notice('Данные о выгрузках сейчас недоступны.')];
  replace(root,intro('Хранилище','Диск, память и файлы секретаря.','ВАШ СЕРВЕР',
    state.demo?[]:[el('a',{href:'https://fleet-140-82-57-176.sslip.io/ops/',target:'_blank',rel:'noopener noreferrer',class:'button secondary'},'Панель сервера')]),
    card('Использование ресурсов','◫',[el('div',{class:'status-grid'},resourceMetric('Диск',data.disk),resourceMetric('Оперативная память',data.memory)),Number.isFinite(data.disk?.free_bytes)&&el('p',{class:'field-hint'},`Свободно на диске: ${byteLabel(data.disk.free_bytes)}.`)]),
    card('Данные секретаря','▤',metadata([['Основная база',byteLabel(data.totals?.archive_bytes)],['Отчёты',byteLabel(data.totals?.report_bytes)],['Файлы выгрузок',byteLabel(data.totals?.export_file_bytes)],['Временные',byteLabel(data.totals?.temporary_bytes)]])),
    card('Выгрузки чатов','▤',[...snapshots,linkButton('Настроить выгрузки','exports','secondary')]),
    card('Файлы','▤',files),Boolean(data.truncated||data.has_more)&&notice('Показана ограниченная часть списка. После очистки обновите раздел, чтобы увидеть оставшиеся файлы.'),
    notice(data.note||'Показываются только файлы, которыми управляет секретарь. Ключи, настройки, системные файлы и база переписки не удаляются этой кнопкой.'));
}
function renderPrivacy(data,selectedId=''){
  const recipients=rows(data.recipients),facts=rows(data.facts),connections=rows(data.connections);const editor=el('div');
  if(selectedId&&recipients.length===1)selectedId=recipients[0].id;
  const gen=state.generation;let editorVersion=0,recipientPicker=null;
  async function editFact(item={}){
    if(state.dirty&&!await confirm('Открыть другой факт?','Несохранённые изменения будут потеряны.','Открыть'))return;
    if(!current(gen))return;
    recipientPicker?.dispose();const version=++editorVersion;state.dirty=false;
    const name=el('input',{value:item.label||'',maxlength:80,placeholder:'Например, удобное время звонков'});
    const content=trackedArea(item.text||'',800,'Информация, которую можно учитывать в ответах…');
    const level=el('select',{'aria-label':'Уровень доступа'},[['public','Общая — для всех'],['trusted','Личная — выбранным людям'],['selected','Особо личная — выбранным людям']].map(([value,label])=>el('option',{value,selected:value===(item.level||'selected')},label)));
    let connectionId=item.connection_id||(connections.length===1?connections[0].id:''),changingScope=false;
    const scope=el('select',{'aria-label':'Подключение для факта',disabled:Boolean(item.id)},el('option',{value:'',selected:!connectionId},'Выберите подключение Telegram'),connections.map(connection=>el('option',{value:connection.id,selected:connection.id===connectionId},connection.label)));
    const choices=el('div');
    const active=()=>current(gen)&&version===editorVersion;
    function makePicker(ids=[],people=[]){
      recipientPicker?.dispose();recipientPicker=createRecipientPicker({el,button,field,notice,notify:toast,
        loadPage:async filters=>{try{return await state.client.get(privacyQuery(filters),state.controller?.signal);}catch(error){if(active()&&['unauthorized','expired_session','forbidden'].includes(error?.code))requestError(error);throw error;}}},
        {selectedIds:ids,selectedRecipients:people,connectionId,initialPage:connectionId?null:data,onChange:()=>{state.dirty=true;},isCurrent:active});
    }
    function permissions(){
      choices.replaceChildren();
      if(!connections.length){choices.append(notice('Сначала подключите Telegram-аккаунт секретаря. После этого можно сохранить факт и выбрать людей.'));return;}
      if(!connectionId&&connections.length){choices.append(notice('Сначала выберите подключение. Разрешения разных аккаунтов хранятся отдельно.'));return;}
      if(level.value==='public'){choices.append(notice('Этот факт сможет использоваться в ответах любому разрешённому собеседнику выбранного подключения.'));return;}
      choices.append(recipientPicker.node);
    }
    makePicker(rows(item.allowed_recipient_ids),rows(item.selected_recipients).length?item.selected_recipients:recipients);
    scope.addEventListener('change',async()=>{
      if(changingScope||item.id)return;const next=scope.value;changingScope=true;scope.disabled=true;
      try{
        if(recipientPicker.values().length&&!await confirm('Сменить подключение?','Выбранные получатели относятся к другому подключению. Для нового подключения выберите их заново.','Сменить'))return;
        if(!active())return;connectionId=next;makePicker();state.dirty=true;permissions();
      }finally{changingScope=false;scope.disabled=Boolean(item.id);scope.value=connectionId;}
    });
    level.addEventListener('change',()=>{state.dirty=true;permissions();});name.addEventListener('input',()=>{state.dirty=true;});permissions();
    const save=actionButton('Сохранить факт','privacy.fact_save',()=>({...(item.id?{id:item.id}:{}),...(connectionId?{connection_id:connectionId}:{}),label:name.value.trim(),text:content.value.trim(),level:level.value,allowed_recipient_ids:level.value==='public'?[]:recipientPicker.values()}),data.revision,{},'');
    save.disabled=!connections.length;
    save.addEventListener('click',event=>{if(!name.value.trim()||!content.value.trim()||(connections.length&&!connectionId)||(level.value!=='public'&&(!recipientPicker.values().length||recipientPicker.values().length>100))){event.stopImmediatePropagation();toast('Укажите подключение, название и текст. Для личного факта выберите от 1 до 100 получателей.');}},{capture:true});
    replace(editor,card(item.id?'Изменить факт':'Новый факт','◇',[connections.length>0&&field('Подключение Telegram',scope,'Факт и разрешения действуют только в этом подключении.'),field('Короткое название',name),field('Текст',content,'До 800 символов. Не сохраняйте пароли и коды входа.'),field('Кому разрешено',level),choices,el('div',{class:'form-actions'},button('Назад',async()=>{if(!state.dirty||await confirm('Закрыть редактирование?','Несохранённый факт будет потерян.','Закрыть')){state.dirty=false;editorVersion++;recipientPicker?.dispose();editor.replaceChildren();}},'secondary'),save)]));editor.scrollIntoView?.({behavior:'smooth',block:'start'});
  }
  const personList=list(selectedId?recipients.filter(person=>person.id===selectedId):[],person=>{
    const style=trackedArea(person.custom_style||'',1000,'Например: отвечай коротко, спокойно и без канцелярита.');
    const group=el('select',{class:'privacy-select','aria-label':'Категория собеседника'},[['none','Без категории'],['my_students','Мои студенты'],['other_students','Студенты других групп'],['personal','Личные контакты'],['selected','Особо доверенные'],['friend','Друг'],['classmate','Одногруппник']].map(([value,label])=>el('option',{value,selected:value===(person.trusted_group||'none')},label)));
    group.addEventListener('change',()=>{state.dirty=true;});
    const eligible=new Set(rows(person.available_fact_ids)),privateFacts=facts.filter(fact=>fact.level!=='public'&&eligible.has(fact.id)),publicFacts=facts.filter(fact=>fact.level==='public'&&eligible.has(fact.id));
    const permitted=new Set(privateFacts.filter(fact=>rows(fact.allowed_recipient_ids).includes(person.id)).map(fact=>fact.id));
    const permissions=el('div',{class:'recipient-choices'},privateFacts.map(fact=>{
      const box=el('input',{type:'checkbox',checked:permitted.has(fact.id),'aria-label':fact.label||'Факт',onChange:()=>{box.checked?permitted.add(fact.id):permitted.delete(fact.id);state.dirty=true;}});
      return el('label',{class:'recipient-choice'},box,el('span',{},el('strong',{},fact.label||'Факт'),el('small',{class:'field-hint'},fact.text||'')));
    }));
    const toggle=button(person.stealth?'Закрыть личную справку':'Разрешить личную справку',async()=>{if(state.dirty&&!await confirm('Изменить доступ?','Несохранённые изменения доступа и стиля будут потеряны.','Изменить'))return;await mutate(toggle,'privacy.recipient',{id:person.id,stealth:!person.stealth,trusted_group:person.trusted_group||'none',custom_style:person.custom_style||''},data.revision);},person.stealth?'secondary':'quiet');
    const save=actionButton('Сохранить доступ и стиль','privacy.recipient',()=>({id:person.id,stealth:Boolean(person.stealth),trusted_group:group.value,custom_style:style.value,...(Array.isArray(person.available_fact_ids)?{allowed_fact_ids:[...permitted]}:{})}),data.revision,{},'quiet');
    return el('div',{class:'privacy-person'},el('div',{class:'setting-row'},el('div',{},el('h3',{},'Доступ к личной справке'),el('p',{},'Разрешает использовать выбранные ниже личные факты в ответах этому человеку. Формат общения не даёт доступа к справке.')),toggle),
      person.pending&&notice('Применится, когда появится подключённый диалог. Сейчас разрешения сохранены для выбранного вами аккаунта.'),
      person.connection_label&&notice('Подключение: '+person.connection_label),
      person.disclosure_warning&&notice(person.disclosure_warning,'warn'),
      Number.isInteger(person.disclosure_chars)&&el('p',{class:'field-hint'},`Разрешённые факты: ${person.disclosure_chars} из ${person.disclosure_limit||2400} символов, включая названия.`),
      field('Тип отношений',group,'Тип отношений не открывает факты. Ваши собственные категории находятся в разделе «Люди и категории».'),
      el('h3',{},'Какие сведения разрешены этому человеку'),privateFacts.length?permissions:el('p',{class:'field-hint'},'Личных фактов пока нет. Добавьте их в разделе «Приватность».'),
      !person.stealth&&privateFacts.length>0&&notice('Выбранные факты сохранены, но не используются, пока доступ к личной справке закрыт.','warn'),
      publicFacts.length>0&&el('div',{class:'notice'},el('strong',{},'Общие факты для всех разрешённых собеседников'),publicFacts.map(fact=>el('p',{},fact.label||'Факт'))),
      field('Как отвечать',style,'До 1 000 символов. Стиль не меняет разрешения на конфиденциальную информацию.'),el('div',{class:'form-actions'},save));
  },empty('Пока нет собеседников','Настройки появятся после сообщений в подключённых диалогах.'));
  if(selectedId){const person=recipients.find(item=>item.id===selectedId);replace(root,intro(person?.name||person?.username||'Собеседник','Точные разрешения и стиль для выбранного аккаунта.','ПРИВАТНОСТЬ'),card('Доступ к информации','◇',personList),el('div',{class:'bottom-actions'},person?.contact_id&&linkButton('Карточка человека','contacts/'+encodeURIComponent(person.contact_id),'secondary'),linkButton('Все факты и люди','privacy','quiet')));return;}
  const filters=state.privacyFilters||{},search=el('input',{type:'search',value:filters.query||'',maxlength:100,placeholder:'Имя или @тег','aria-label':'Поиск людей с доступом',autocomplete:'off'});
  const searchPage=async offset=>{if(state.dirty&&!await confirm('Перейти к поиску?','Несохранённый факт будет потерян.','Перейти'))return;state.dirty=false;await loadPrivacyPage({query:search.value.trim(),offset});};
  const factPage=async factOffset=>{if(state.dirty&&!await confirm('Перейти к фактам?','Несохранённый факт будет потерян.','Перейти'))return;state.dirty=false;await loadPrivacyPage({...filters,factOffset});};
  search.addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();searchPage(0);}});
  replace(root,intro('Личные факты','Вы решаете, что секретарь может сказать каждому человеку.','ЛИЧНЫЕ ГРАНИЦЫ'),notice('Личные факты доступны только выбранным аккаунтам с разрешённым доступом к справке. Имя, манера общения и категория сами по себе не дают разрешения.'),
    linkButton('Люди и категории','contacts','secondary full'),
    card('Ответы от вашего имени','◯',[el('div',{class:'contact-search'},field('Найти человека',search),button('Найти',()=>searchPage(0),'secondary')),list(recipients,person=>el('button',{type:'button',class:'row-link',onClick:()=>navigate('privacy/'+encodeURIComponent(person.id))},el('div',{class:'avatar','aria-hidden':'true'},initials(person.name||person.username)),el('div',{class:'row-content'},el('span',{class:'row-title'},person.name||person.username||'Собеседник'),el('div',{class:'row-meta'},pill(person.pending?'Ожидает диалога':person.stealth?'Справка разрешена':'Справка закрыта',person.stealth?'green':'neutral'),person.connection_label&&el('span',{},person.connection_label))),el('span',{class:'chevron','aria-hidden':'true'},'›')),empty('Пока нет собеседников','Добавьте точного человека через Telegram в разделе «Люди и категории».')),el('div',{class:'form-actions'},button('Предыдущие',()=>searchPage(Math.max(0,(data.offset||0)-30)),'quiet',{disabled:!(data.offset>0)}),button('Следующие',()=>searchPage(data.next_offset),'quiet',{disabled:!Number.isInteger(data.next_offset)}))],null,'privacy-card'),
    card('Факты и разрешения','◇',list(facts,item=>el('div',{class:'storage-file'},el('div',{class:'row-content'},el('span',{class:'row-title'},item.label||'Факт'),el('div',{class:'row-meta'},pill(({public:'Общая информация',trusted:'Личная информация',selected:'Особо личная информация'})[item.level]||'Доступ не определён',item.level==='public'?'neutral':'green'),item.level!=='public'&&el('span',{},`${rows(item.allowed_recipient_ids).length} получателей`))),button('Изменить',()=>editFact(item),'quiet small'),actionButton('Удалить','privacy.fact_delete',{id:item.id},data.revision,{confirmation:['Удалить факт?','Секретарь перестанет использовать этот факт в новых ответах. Уже отправленные сообщения останутся у получателей.','Удалить',true]},'danger small')),empty('Личные факты не добавлены','Создайте факт и выберите, кому он разрешён.')),button('Добавить факт',()=>editFact(),'quiet small')),
    Number.isInteger(data.facts_total)&&data.facts_total>10&&el('div',{class:'form-actions'},button('Предыдущие факты',()=>factPage(Math.max(0,(data.facts_offset||0)-10)),'quiet',{disabled:!(data.facts_offset>0)}),button('Следующие факты',()=>factPage(data.facts_next_offset),'quiet',{disabled:!Number.isInteger(data.facts_next_offset)})),editor);
}
function renderArchives(data){
  const recipients=rows(data.recipients),selected=new Set();const output=el('div');
  const file=el('input',{type:'file',accept:'.json,application/json','aria-label':'Экспорт Telegram в формате JSON'});
  file.addEventListener('change',()=>{state.dirty=Boolean(file.files?.length)||selected.size>0;});
  const generation=state.generation;
  const recipientBrowser=createDialogBrowser({el,button,field,notice,isCurrent:()=>current(generation),
    loadPage:filters=>state.client.get('/recipients?'+new URLSearchParams(filters),state.controller?.signal)},
    {initialPage:data,multiple:true,onChange:ids=>{selected.clear();ids.forEach(id=>selected.add(id));state.dirty=Boolean(file.files?.length)||selected.size>0;}});
  const choices=recipientBrowser.node;
  const submit=button('Добавить переписку',async()=>{
    const source=file.files?.[0];if(!source||!selected.size){toast('Выберите JSON-файл и людей, чью переписку нужно добавить.');return;}
    if(!/\.json$/i.test(source.name)||!source.size||source.size>Math.min(data.max_import_bytes||16*1024*1024,16*1024*1024)){replace(output,notice('Выберите JSON-архив до 16 МБ, без самих аудио- и видеофайлов.','error'));return;}
    if(submit.disabled)return;
    const gen=state.generation;submit.disabled=true;submit.textContent='Добавляем переписку…';output.replaceChildren();
    try{
      const result=await state.client.importArchive(source,[...selected],state.controller?.signal);if(!current(gen))return;
      state.dirty=false;file.value='';selected.clear();recipientBrowser.clear();
      replace(output,notice(result.message||'Импорт завершён. Повторные записи не добавляются.'),metadata([['Добавлено',countLabel(result.imported)],['Уже были',countLabel(result.duplicates)],['Конфликты',countLabel(result.conflicts)],['Пропущено чатов',countLabel(result.skipped_chats)],['Пропущено сообщений',countLabel(result.skipped_messages)],['Без расшифровки',countLabel(result.media_without_transcript)]]));
    }catch(error){if(current(gen)&&error.name!=='AbortError')requestError(error,output);}
    finally{submit.disabled=false;submit.textContent='Добавить переписку';}
  },'');
  replace(root,intro('Архивы диалогов','Прошлая переписка помогает отвечать с учётом договорённостей.','ПАМЯТЬ СЕКРЕТАРЯ'),
    card('Сохранённая переписка','≡',[metadata([['Сообщений',countLabel(data.messages)],['Из импорта',countLabel(data.imported_messages)]]),notice(data.note||'Новые сообщения сохраняются по мере получения. Прошлую историю Telegram можно добавить отдельным экспортом.')]),
    card('Добавить прошлую историю','↥',[
      el('ol',{class:'import-steps'},el('li',{},'В Telegram Desktop откройте нужный чат → меню ⋮ → «Экспорт истории чата».'),el('li',{},'Выберите формат JSON, нужный период и отключите загрузку медиафайлов.'),el('li',{},'Выберите файл здесь и отметьте конкретных людей. Импортируются только сопоставленные личные диалоги.')),
      field('Файл экспорта',file,`До ${byteLabel(data.max_import_bytes||16*1024*1024)} и ${data.max_import_records||5000} записей за один импорт.`),
      el('h3',{},'Чью переписку добавить'),choices,!recipients.length&&notice('Пока нет известных диалогов для сопоставления. Сначала собеседник должен написать в подключённый чат.','warn'),
      el('p',{class:'field-hint'},'В списке только люди, уже известные подключённому боту. Старую историю Telegram бот сам не получает. Если человека нет, сначала нужно получить его сообщение в разрешённом диалоге.'),
      el('p',{class:'field-hint'},'Оригиналы голосовых и видеокружков не загружаются. Если в экспорте нет расшифровки, запись не превращается в выдуманный текст.'),
      el('div',{class:'form-actions'},submit),output]),notice('Во время импорта текст не отправляется нейросети. Сохранённый архив остаётся на сервере; в ответы добавляется ограниченный фрагмент подходящего диалога.'));
}
function renderContext(data){
  const personal=data.scope!=='business';const limit=data.max_length||(personal?3000:800);
  const input=trackedArea(data.text||'',limit,personal?'Расскажите, что важно учитывать в ваших задачах…':'Укажите факты, которые разрешено использовать в ответах людям…');
  const counter=el('span',{class:'count'},`${input.value.length} / ${limit}`);input.addEventListener('input',()=>{counter.textContent=`${input.value.length} / ${limit}`;});
  const save=actionButton('Сохранить','context.save',()=>({scope:personal?'personal':'business',text:input.value}),data.revision,{},'');
  const clear=actionButton('Удалить контекст','context.clear',{scope:personal?'personal':'business'},data.revision,{confirmation:['Удалить этот контекст?',personal?'Текст больше не будет добавляться к вашим личным AI-задачам.':'Секретарь перестанет использовать общую справку в ответах людям.','Удалить',true]},'danger');
  replace(root,intro(personal?'Мой контекст':'Общая справка',personal?'То, что секретарю полезно знать для ваших личных AI-задач.':'Информация, которую можно учитывать в ответах другим людям.','КОНТЕКСТ'),
    card('',null,[el('div',{class:'field-top'},el('h3',{},personal?'Личная справка':'Справка для ответов'),counter),field('Текст контекста',input,personal?'Этот текст не передаётся в ответы собеседникам.':'До 800 символов. Избегайте секретов и личных сведений, которые не хотите использовать в ответах.'),
      el('div',{class:'form-actions'},data.text&&clear,save)]),
    notice(personal?'Личный контекст работает во всех режимах разговора с помощником. Режим выбирается в настройках или перед отправкой сообщения.':'Отдельную справку для человека можно добавить в его карточке диалога. Она используется вместе с общей справкой.'));
}
function renderSummaries(data){
  const result=el('div');const schedule=rows(data.summary_schedule).join(' · ')||'06:00 · 15:00 · 21:00';
  const create=actionButton('Создать файл отчёта','summary.create',{},data.revision,{refresh:false,onResult:value=>{result.replaceChildren(value.summary?el('div',{class:'result-text'},value.summary):notice(value.message||'Запрос обработан. Подтверждение доставки можно проверить в личном чате и истории ниже.'));}},'');
  replace(root,intro('Отчёты о переписке','Всё написанное каждым человеком за период с прошлого отчёта.','ОБЗОР ПЕРЕПИСКИ'),available('summaries')?card('Подготовить отчёт','≡',[el('p',{class:'body-text'},'Отдельный оформленный HTML-файл приходит в ваш личный чат Telegram. В нём — сведения о собеседниках, краткая сводка и полный текст новых сообщений с отметками источника.'),el('div',{class:'setting-row'},el('div',{},el('h3',{},'Автоматическое расписание'),el('p',{},'По московскому времени.')),pill(schedule,'neutral')),create,result]):unavailable(),journalCard('summaries'),notice('Почтовые письма не входят в автоматические AI-сводки. Сводка конкретного письма создаётся только кнопкой в его карточке.'));
}
function renderNotifications(data){replace(root,intro('Уведомления','Важные события приходят в ваш личный чат с ботом.','БЫТЬ В КУРСЕ'),available('notifications')?card('Личные уведомления','♧',[
  el('p',{class:'body-text'},'Изменённые и удалённые сообщения, важные вопросы, сводки и предложения встреч.'),
  el('div',{class:'setting-row'},el('div',{},el('h3',{},'Доставка владельцу'),el('p',{},'Другим людям эти сообщения не отправляются.')),pill(data.notifications_enabled?'Подключена':'Нужна настройка',data.notifications_enabled?'green':'amber')),
  el('div',{class:'bottom-actions'},actionButton('Подключить мой чат','notifications.connect',{},data.revision,{},'quiet'),actionButton('Тест уведомления','notifications.test',{},data.revision,{refresh:false,onResult:result=>toast(result.message||'Проверьте личный чат с ботом.')},'secondary'))]):unavailable(),journalCard('notifications'));}
function journalCard(scope){
  const contents=el('div',{role:'status'},el('p',{class:'small-muted'},'Загружаем сохранённые записи…'));
  const refresh=button('Обновить историю',()=>read(),'quiet small');
  const section=card(scope==='summaries'?'История сводок':'История уведомлений','≡',[contents,el('p',{class:'field-hint'},'Здесь появляются записи, созданные после включения истории. Срок — до 30 дней, общий предел для сводок и уведомлений — 100 записей.')],refresh);
  async function read(){
    if(refresh.disabled)return;
    const gen=state.generation;refresh.disabled=true;contents.setAttribute('aria-busy','true');
    try{const data=await state.client.get('/journal?scope='+scope,state.controller?.signal);if(!current(gen))return;
      replace(contents,list(rows(data.items),item=>{const status=journalState(item.status);return el('button',{type:'button',class:'row-link',onClick:()=>navigate(scope+'/'+encodeURIComponent(item.id))},el('div',{class:'row-content'},el('span',{class:'row-title'},journalKind(item.kind)),el('div',{class:'row-meta'},el('span',{},journalDate(item.created_at)),pill(status.label,status.tone)),item.preview&&el('p',{class:'row-preview'},item.preview)),el('span',{class:'chevron','aria-hidden':'true'},'›'));},empty('История пока пуста','Новые записи появятся здесь после их подготовки. Чтение истории не создаёт сводок и не отправляет уведомлений.')));
    }catch(error){if(current(gen)&&error.name!=='AbortError'){replace(contents,notice('История сейчас недоступна. Нажмите «Обновить историю», чтобы проверить ещё раз.','warn'));if(error.status===401||error.code==='forbidden')requestError(error,section);}}
    finally{if(current(gen)){refresh.disabled=false;contents.removeAttribute('aria-busy');}}
  }
  read();return section;
}
function renderJournalDetail(data,scope){
  const item=data.item;if(!item){replace(root,intro('Запись недоступна','Обновите историю и выберите запись ещё раз.'),linkButton('К истории',scope,'quiet'));return;}
  const status=journalState(item.status);
  replace(root,intro(journalKind(item.kind),'Сохранённый текст доступен только вам.','ИСТОРИЯ'),card('',null,[pill(status.label,status.tone),
    metadata([['Создано',journalDate(item.created_at)],['Обновлено',item.updated_at!==item.created_at?journalDate(item.updated_at):null]]),
    notice(status.message,item.status==='uncertain'?'warn':''),
    typeof item.text==='string'&&item.text?el('div',{class:'body-text'},item.text):empty('Текст пока недоступен','Обновите запись, чтобы проверить результат подготовки.'),
    Boolean(item.truncated)&&notice('Показана сохранённая часть длинного текста.','warn'),el('div',{class:'bottom-actions'},linkButton('К истории',scope,'quiet'))]));
}
function renderStatus(data){
  const status=data.status||{};
  const googleReady=status.google_ready??state.bootstrap.status?.google_ready;
  const grokReady=status.grok_ready??state.bootstrap.status?.grok_ready;
  const facts=items=>el('div',{class:'status-grid'},items.map(([label,value])=>el('div',{class:'status-fact'},el('span',{},label),el('strong',{},value))));
  replace(root,intro('Состояние секретаря','Локальные настройки и сохранённые данные.','ПРОВЕРКА СОСТОЯНИЯ'),
    card('Основные функции','◫',facts([
      ['Автоответы',data.enabled===true?'Включены':data.enabled===false?'На паузе':'Не проверено'],['Общая модель',MODELS.some(model=>model.id===data.model)?modelName(data.model):'Не проверено'],
      ['Google',googleReady===true?'Подключён':googleReady===false?'Нужна проверка':'Не проверено'],
      ['Grok',grokReady===true?'Доступен':grokReady===false?'Не подключён':'Не проверено'],
      ['Личные AI-задачи',localFlag(status.owner_ask)],['Голосовые в чатах',localFlag(status.voice)],
      ['Личный чат уведомлений',data.notifications_enabled===true?'Подключён':data.notifications_enabled===false?'Не подключён':'Не проверено'],
      ['Изменения и удаления',localFlag(status.change_notifications)],
      ['После моей реплики · текущий режим',Number.isFinite(data.owner_pause_seconds)?(data.owner_pause_seconds===0?'Без паузы':`${data.owner_pause_seconds} сек`):'Не проверено'],['Сбор входящих',Number.isFinite(data.reply_delay_seconds)?`${data.reply_delay_seconds} сек`:'Не проверено']
    ])),
    card('Данные и сводки','≡',[facts([
      ['База данных',({ready:'Доступна',missing:'Не найдена',unavailable:'Не удалось проверить'})[status.database]||'Не проверено'],
      ['Сообщений до сводки',countLabel(status.pending_messages)],['Сохранённых медиафайлов',countLabel(status.media_files,status.media_limited===true)],
      ['Расписание сводок',rows(data.summary_schedule).join(' · ')||'Не проверено']
    ]),status.checked_at&&el('p',{class:'field-hint'},'Проверено '+dateTime(status.checked_at)+' · Москва')]),
    card('Почта и календарь','↗',connectionCards(data.connections||[])),
    notice('Это проверка локального состояния. Приём сообщений Telegram, доставка уведомлений и ответы AI здесь не тестируются. Подключённый личный чат нужен для получения уведомлений.'));
}
function renderHelp(){replace(root,intro('Просто о главном','Короткие ответы на частые вопросы.','ПОМОЩЬ'),card('Как устроен секретарь','?',[
  ['Как остановить ответы?', 'Нажмите «Приостановить» в разделе «Дела». Почта, календарь и настройки продолжат работать. Вернуть ответы можно кнопкой «Снять общую паузу».'],
  ['Почему секретарь молчит после моей реплики?', 'В «Паузы автоответов» → «После моего сообщения» задаётся пауза для ответов людям. Во время неё бот не сохраняет и не обрабатывает новые входящие, не отвечает на них и не ставит их в очередь. После окончания нужно новое сообщение собеседника: оно запускает ожидание вашего ответа и сбор серии. Каждая ваша ручная реплика начинает паузу заново и отменяет уже готовящийся ответ. Ноль сразу снимает эту паузу, но не возвращает пропущенные сообщения в очередь. Нахождение онлайн её не включает.'],
  ['Как настроить манеру ответов?', 'Откройте «Мой стиль» и выберите человека. Стелс — единый формат без постоянной подписи. Помощник честно раскрывает свою роль на прямой вопрос и при обсуждении личного участия. Флирт и стёб включаются отдельно для конкретного человека на 20 минут. Права доступа и паузы сохраняются.'],
  ['Какая справка используется?', 'Личный контекст — только в ваших AI-задачах. Общая справка и справка человека используются в ответах людям, включая Grok.'],
  ['Почему я не вижу старые письма?', 'Пересылка доставляет новые письма после её включения. Старые письма на исходном Яндексе или университетском сервере не появляются в Gmail сами. Обновление почты показывает доступные письма из подключённого Gmail.'],
  ['Отправляются ли письма ИИ?', 'Только после нажатия «Сделать сводку» для конкретного письма. Автоматическая обработка писем ИИ выключена.'],
  ['Кто видит мои события?', 'В этом личном приложении — только вы. Собеседник получает ответ о занятости без названий и деталей. Запись встречи требует вашего подтверждения.'],
  ['Как вернуться назад?', 'Стрелка вверху или кнопка Telegram возвращает на уровень выше. Нижние вкладки открывают нужный главный раздел. Несохранённый ввод можно оставить или отменить.']
].map(([title,text])=>el('details',{class:'details-disclosure'},el('summary',{},title),el('p',{class:'body-text'},text)))),botLink()&&button('Открыть чат бота',openBot,'quiet'));}

function updateTelegramTheme(){
  const theme=effectiveTheme(state.theme,telegram?.colorScheme,systemAppearance?.matches===true);
  document.documentElement.dataset.theme=theme;
  const safe=telegram?.safeAreaInset||{};const content=telegram?.contentSafeAreaInset||{};
  for(const edge of ['top','bottom'])document.documentElement.style.setProperty(`--tg-safe-area-inset-${edge}`,`${Math.min(150,Math.max(0,Number(safe[edge]||0)+Number(content[edge]||0)))}px`);
  const color=theme==='dark'?'#10231a':'#f3f7f4';
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content',color);
  try{if(!state.demo&&telegram?.isVersionAtLeast?.('6.1')){telegram.setHeaderColor?.(color);telegram.setBackgroundColor?.(color);}}catch{}
}
async function resumeAfterPause(){
  if(document.hidden){state.hiddenAt=Date.now();return;}
  const elapsed=state.hiddenAt?Date.now()-state.hiddenAt:0;state.hiddenAt=0;
  if(state.pickerPending&&state.authenticated&&!state.dirty&&!state.mutating){state.pickerPending=false;state.contactSelection?.clear();await navigate('contacts',{force:true});return;}
  if(!state.authenticated||elapsed<30000)return;
  const editing=['INPUT','TEXTAREA','SELECT'].includes(document.activeElement?.tagName)||document.activeElement?.isContentEditable===true;
  if(canResumeRefresh({...state,modalOpen:$('modal').open,editing,voice:Boolean(voiceInput)},elapsed))await loadRoute(state.route);
  else if(!state.loading)setConnection('ready',state.demo?'Демо · вымышленные данные':'Данные до паузы · обновите ↻');
}
async function start(){
  if(state.starting)return;
  clearContactState();
  state.starting=true;state.authenticated=false;state.generation+=1;
  state.controller?.abort();state.client?.dispose();disposeVoice();disposeHome();loadingStart();
  telegram=globalThis.Telegram?.WebApp;
  state.demo=isDemoLocation(location);$('demo-banner').hidden=!state.demo;
  try{
    if(!state.demo&&!telegram){
      // The SDK can finish after the page module on a slow connection.
      for(let attempt=0;attempt<20&&!telegram;attempt++){
        await new Promise(resolve=>setTimeout(resolve,100));telegram=globalThis.Telegram?.WebApp;
      }
    }
    if(!state.demo&&!telegram)throw new ApiError('network','Не удалось подключиться к Telegram.');
    // Reveal the page even when authentication is unavailable; avoid an endless Telegram loader.
    if(!state.demo){telegram?.ready?.();telegram?.expand?.();}
    if(state.demo){const {DemoClient}=await import('./demo.mjs');state.client=new DemoClient();}
    else{state.client=new Client();await state.client.authenticate(telegram?.initData||'');}
    state.bootstrap=await state.client.get('/bootstrap');state.authenticated=true;state.dirty=false;
    updateTelegramTheme();if(!state.demo&&!telegramBound){telegramBound=true;
    if(telegram?.isVersionAtLeast?.('6.1'))telegram.BackButton?.onClick?.(()=>navigate(parentRoute(state.route)));
    telegram?.onEvent?.('themeChanged',updateTelegramTheme);telegram?.onEvent?.('safeAreaChanged',updateTelegramTheme);telegram?.onEvent?.('contentSafeAreaChanged',updateTelegramTheme);}
    await loadRoute(location.hash.slice(1)||'overview');
  }catch(error){state.client?.dispose();startupError(error);}
  finally{state.starting=false;}
}
$('back').addEventListener('click',()=>navigate(parentRoute(state.route)));
$('refresh').addEventListener('click',async()=>{if(state.mutating||$('modal').open){toast('Дождитесь завершения действия.');return;}if(!state.dirty||await confirm('Обновить данные?','Несохранённый текст будет удалён.','Обновить')){state.dirty=false;loadRoute(state.route);}});
window.addEventListener('hashchange',async()=>{if(!state.authenticated)return;const requested=location.hash.slice(1)||'overview';if(state.dirty&&!await confirm('Оставить изменения?','Несохранённый текст будет удалён.','Перейти')){history.replaceState(null,'','#'+state.route);return;}state.dirty=false;loadRoute(requested);});
window.addEventListener('offline',()=>setConnection('error','Нет сети · данные могли устареть'));
window.addEventListener('online',()=>{if(state.authenticated)toast('Соединение восстановлено. Обновите данные.');});
window.addEventListener('pagehide',()=>{disposeVoice();disposeHome();clearContactState();state.client?.dispose();state.bootstrap={};state.authenticated=false;replace(root,);});
window.addEventListener('pageshow',event=>{if(event.persisted)location.reload();});
document.addEventListener('visibilitychange',resumeAfterPause);
systemAppearance?.addEventListener?.('change',updateTelegramTheme);
updateTelegramTheme();
start();
