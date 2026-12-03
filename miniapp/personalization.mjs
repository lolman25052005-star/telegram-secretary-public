/* Owner-only presentation. No networking, model calls or browser storage here. */
import {createDialogBrowser} from './contacts.mjs';
import {replyModelName} from './api.mjs';
export function adaptationEvidenceCopy(evidence){
  const titles={available:'Примеры для ответов подготовлены',review_required:'Есть примеры на проверке',collecting:'Собираются примеры вашей речи',empty:'Примеров речи пока нет'};
  const valid=value=>Number.isSafeInteger(value)&&value>=0&&value<=1000000;
  if(!evidence||!Object.hasOwn(titles,evidence.status)||!valid(evidence.manual_samples)||!valid(evidence.pending_review)||
    !['owner','history','ai'].every(key=>valid(evidence.approved_examples?.[key])))return null;
  const historical=evidence.historical_numeric_samples??0;
  if(!valid(historical)||historical>500)return null;
  const approved=evidence.approved_examples;
  const title=historical>0&&!Object.values(approved).some(count=>count>0)?'Статистика манеры подготовлена':titles[evidence.status];
  return title+'. Подтверждённых ручных сообщений: '+evidence.manual_samples+
    '. Одобренных примеров: ваших '+approved.owner+', из истории '+approved.history+', ИИ '+approved.ai+
    (historical>0?'. Статистика этого диалога: '+historical+' исходящих сообщений из архива, без цитат и переноса фактов':'')+
    '. Ожидают проверки: '+evidence.pending_review+'. Это доступные образцы манеры, а не оценка качества ответов.';
}
export const STYLE_CHOICES=Object.freeze([
  {id:'friendly',label:'Дружелюбный',description:'Живо и доброжелательно, без лишней фамильярности.'},
  {id:'business',label:'Деловой',description:'По делу: понятный ответ, детали и следующий шаг.'},
  {id:'formal',label:'Официальный',description:'Спокойные формулировки, факты отдельно от предположений.'},
  {id:'organizer',label:'Организатор',description:'Помогает уточнить цель, время и договорённости.'},
  {id:'flirt',label:'Флирт',description:'Лёгкое внимание — только для выбранного вами человека.',manual:true},
  {id:'troll',label:'Стёб',description:'Сарказм и подколы по ситуации — только по вашему выбору.',manual:true}
]);
export const PARAMETER_FIELDS=Object.freeze([
  {id:'warmth',label:'Теплота',values:['Сдержанно','Доброжелательно','Тепло','Очень тепло']},
  {id:'formality',label:'Официальность',values:['Разговорно','Нейтрально','Деловито','Официально']},
  {id:'directness',label:'Прямота',values:['Мягко','Спокойно','Прямо','Очень прямо']},
  {id:'brevity',label:'Краткость',values:['Подробно','Умеренно','Коротко','Очень коротко']},
  {id:'humor',label:'Юмор',values:['Без юмора','Иногда','Заметно','Часто']},
  {id:'profanity',label:'Мат',values:['Без мата','Редко','По ситуации','Выраженно']},
  {id:'troll_intensity',label:'Интенсивность стёба',values:['Без подколов','Лёгкая ирония','Заметный сарказм','Резкий стёб']},
  {id:'emojis',label:'Эмодзи',values:['Без эмодзи','Редко','Умеренно','Часто']},
  {id:'initiative',label:'Инициатива',values:['Только ответ','Один нужный вопрос','Предложить шаг','Проактивно']},
  {id:'address',label:'Обращение',values:[['auto','По контексту'],['ty','На «ты»'],['vy','На «вы»']]}
]);
export const FEEDBACK_CHOICES=Object.freeze([
  {id:'use',label:'Использовать как образец'},
  {id:'old',label:'Это мой старый стиль'},
  {id:'too_soft',label:'Слишком мягко'},
  {id:'too_harsh',label:'Слишком резко'},
  {id:'not_mine',label:'Не мой стиль'},
  {id:'good_meaning_wrong_form',label:'Смысл верный, форма не моя'}
]);
export function opaqueId(value){return typeof value==='string'&&/^[A-Za-z0-9_-]{1,256}$/.test(value);}
export function styleLabel(value){return value==='auto'?'Авто':STYLE_CHOICES.find(item=>item.id===value)?.label||'Не выбран';}
export function personalizationAvailability(data){
  if(data?.available!==true)return {available:false,ready:false,title:'Пока недоступно',text:'Настройка вашего стиля ещё не подключена к этой версии сервера.'};
  if(data.ready!==true)return {available:true,ready:false,title:'Нужна настройка',text:'Интерфейс подключён, но сервер ещё не подтвердил готовность функции. Автоответы в новом стиле пока не включены.'};
  return {available:true,ready:true};
}
export function parametersFrom(values={}){
  return Object.fromEntries(PARAMETER_FIELDS.map(field=>[field.id,field.id==='address'?(['auto','ty','vy'].includes(values.address)?values.address:'auto'):(Number.isInteger(values[field.id])&&values[field.id]>=0&&values[field.id]<=3?values[field.id]:field.id==='profanity'?0:1)]));
}
export function specialStateCopy(policy={},now=Date.now()){
  const expiry=typeof policy.special_expires_at==='number'?policy.special_expires_at*1000:Date.parse(policy.special_expires_at);
  if(policy.special_state==='stopped_context')return {label:'Остановлен по контексту',tone:'amber',text:'Разговор изменился или собеседник попросил прекратить. Режим сам не возобновится.'};
  if(policy.special_state==='manual'&&(!Number.isFinite(expiry)||expiry>now))return {label:'Включён вручную',tone:'green',text:Number.isFinite(expiry)?'Действует до '+new Intl.DateTimeFormat('ru-RU',{timeZone:'Europe/Moscow',hour:'2-digit',minute:'2-digit'}).format(expiry)+' МСК. Можно выключить раньше.':'Включён только для этого человека. Срок действия сервер не указал.'};
  if(policy.special_state==='manual')return {label:'Срок завершён',tone:'neutral',text:'Для нового включения нужен ваш выбор. Автоматического продления нет.'};
  return {label:'Выключен',tone:'neutral',text:'Флирт и стёб не включаются по догадке ИИ и не действуют одновременно.'};
}
export function draftStateCopy(value){
  return ({prepared:{label:'Готовится',text:'Текст ещё не готов к отправке.',editable:false},
    ready:{label:'Ожидает вашего решения',text:'Черновик пока не отправлен собеседнику.',editable:true},
    sending:{label:'Отправляется',text:'Запрос принят. Дождитесь подтверждения; повторно не отправляем.',editable:false},
    delivered:{label:'Отправлен',text:'Telegram подтвердил доставку.',editable:false},
    sent:{label:'Отправлен',text:'Telegram подтвердил доставку.',editable:false},
    rejected:{label:'Отклонён',text:'Этот черновик не отправляется.',editable:false},
    cancelled:{label:'Устарел',text:'Контекст или настройки изменились. Этот черновик больше не отправляется.',editable:false},
    expired:{label:'Срок истёк',text:'Ответ не отправлен. Срок согласования закончился; старый текст больше не отправляется.',editable:false},
    uncertain:{label:'Доставка не подтверждена',text:'Перед новой отправкой проверьте диалог. Автоматического повтора нет.',editable:false}})[value]||{label:'Статус не получен',text:'Обновите список. Отправка недоступна до проверки состояния.',editable:false};
}
export function calibrationState(data={}){
  if(Number.isInteger(data.round)&&data.round>=0&&data.round<=5){
    return {total:5,step:data.round+1,complete:data.complete===true,canAnswer:data.complete!==true&&data.round<5&&typeof data.question==='string'&&Boolean(data.question.trim()),
      progress:data.complete===true?'Ответы собраны':`Ситуация ${data.round+1} из 5`,canFinish:data.can_finish===true&&data.round>=3};
  }
  const total=Number.isInteger(data.total)&&data.total>=3&&data.total<=5?data.total:null;
  const step=Number.isInteger(data.step)&&data.step>=1&&total&&data.step<=total?data.step:null;
  return {total,step,complete:data.status==='complete',canAnswer:data.status==='awaiting_answer'&&Boolean(step)&&typeof data.situation==='string'&&Boolean(data.situation.trim()),
    progress:step?`Ситуация ${step} из ${total}`:'Короткая настройка стиля'};
}
export function draftPermissions(draft={}){
  const state=draftStateCopy(draft.delivery_state==='sent'?'sent':draft.state||draft.status),identity=opaqueId(draft.id)&&Number.isInteger(draft.revision)&&draft.revision>=0;
  return {edit:Boolean(identity&&state.editable&&draft.can_edit===true),send:Boolean(identity&&state.editable&&draft.can_send===true&&typeof draft.body==='string'&&draft.body.trim()&&draft.body.length<=3500),reject:Boolean(identity&&state.editable&&draft.can_reject===true)};
}
export function approvalQueueState(data={}){
  if(data.status==='loading'||!data.status)return {label:'Проверяем ответы…',text:'Здесь собраны ответы, которые ждут вашего решения.'};
  if(data.status!=='ready'||data.available!==true||data.ready!==true||!Number.isInteger(data.pending_count)||data.pending_count<0)return {label:'Не удалось обновить',text:'Откройте очередь, чтобы проверить ответы. Отсутствие связи не означает, что очередь пуста.'};
  return {count:data.pending_count,label:String(data.pending_count),text:data.pending_count?'Проверьте получателя и текст. Одобрение отправит ответ именно этому человеку.':'Ответов, ожидающих согласования, пока нет. Обновите экран, чтобы проверить новые.'};
}
export function stealthOverview(data={},secretaryEnabled){
  const global=data.global||{},known=data.available===true&&data.ready===true&&typeof global.enabled==='boolean'&&typeof global.global_stealth==='boolean'&&Number.isInteger(data.revision)&&data.revision>=0;
  const model=({sol:'Для сложных задач',luna:'Стандартный',auto:'Авто'})[data.stealth_model]||null,modelReady=model&&data.stealth_model_ready===true;
  if(!known)return {known:false,active:false,label:'Состояние стелса не получено',description:'Обновите экран для проверки. Настройки не изменены.',model:'Модель стелса не подтверждена'};
  const selected=data.stealth_only===true||global.global_stealth;
  const speedKnown=typeof global.timing_auto_enabled==='boolean',speedEnabled=global.timing_auto_enabled===true,active=(data.stealth_only===true||global.enabled)&&selected&&secretaryEnabled===true&&speedEnabled&&Boolean(modelReady);
  return {known:true,active,selected,label:active?'Стелс · готов отвечать':!speedKnown?'Состояние пауз не получено':!speedEnabled||secretaryEnabled!==true?'Ответы на паузе':!modelReady?'Модель не готова':'Настройки требуют проверки',
    description:!speedKnown?'Обновите экран или откройте настройки пауз для проверки.':!speedEnabled?'Автоответы отключены в настройках пауз.':data.stealth_only===true?'Естественные ответы без постоянной подписи. На прямой вопрос помощник честно сообщает, что он ИИ.':'Проверьте подключение и настройки ответов.',
    model:modelReady?'Режим: '+model:model?model+' пока недоступен · автоматической замены нет':'Модель стелса не подтверждена',
    waitConfigured:global.timing_configured!==false,wait:Number.isInteger(global.stealth_wait_seconds)&&global.stealth_wait_seconds>=0?(global.stealth_wait_seconds===0?'Сразу':global.stealth_wait_seconds%60===0?`${global.stealth_wait_seconds/60} мин`:`${global.stealth_wait_seconds} сек`):'Не получено'};
}

export function createPersonalizationViews(ui){
  const {el,card,intro,notice,empty,button,linkButton,pill,field,trackedArea,actionButton,replace,root,state}=ui;
  const list=value=>Array.isArray(value)?value:[];
  const revision=data=>Number.isInteger(data?.revision)&&data.revision>=0?data.revision:undefined;
  function stealthTimingButton(){
    return linkButton('Паузы ответов','timing','secondary');
  }
  function availability(data){
    const result=personalizationAvailability(data);
    if(result.ready)return true;
    replace(root,intro('Мой стиль','Вы выбираете манеру, а важные решения остаются за вами.'),card(result.title,'◐',notice(result.text,result.available?'warn':'')),linkButton('К настройкам','settings','quiet'));
    return false;
  }
  function parameterEditor(values){
    const initial=parametersFrom(values),inputs={};
    const fields=PARAMETER_FIELDS.map(item=>{
      const options=item.id==='address'?item.values:item.values.map((label,index)=>[String(index),label]);
      const select=el('select',{},options.map(([value,label])=>el('option',{value,selected:value===String(initial[item.id])},label)));
      select.addEventListener('change',()=>{state.dirty=true;});inputs[item.id]=select;
      return field(item.label,select);
    });
    return {node:el('div',{class:'parameter-grid'},fields),values:()=>Object.fromEntries(PARAMETER_FIELDS.map(item=>[item.id,item.id==='address'?inputs[item.id].value:Number(inputs[item.id].value)]))};
  }
  function styles(value,onChange,{manual=false}={}){
    const choices=manual?STYLE_CHOICES:STYLE_CHOICES.filter(item=>!item.manual);
    return el('div',{class:'style-grid'},choices.map(item=>button(el('span',{},el('strong',{},item.label),el('span',{class:'field-hint'},item.description)),()=>onChange(item.id),'secondary',{'aria-pressed':String(item.id===value),'data-style':item.id})));
  }
  function profileCard(data={}){
    const observed=list(data.observed_examples),desired=list(data.desired_examples);
    const examples=(items,canApprove=false)=>items.length?el('div',{},items.map(item=>{
      let approve=null;
      if(canApprove&&item.approved===false&&['owner','owner_edit'].includes(item.origin)&&opaqueId(item.id)&&opaqueId(data.id)&&revision(data)!==undefined){
        approve=actionButton('Использовать манеру','personalization.example_approve',{id:data.id,example_id:item.id},revision(data),{},'quiet small');
        guard(approve,()=>!state.dirty,'Сначала сохраните изменения манеры или обновите карточку. Затем примените пример.');
      }
      const remove=opaqueId(item.id)&&opaqueId(data.id)?actionButton('Удалить пример','personalization.example_delete',{id:data.id,example_id:item.id},revision(data),{},'quiet small'):null;
      if(remove)guard(remove,()=>!state.dirty,'Сначала сохраните изменения или обновите карточку.');
      return el('div',{class:'style-example'},el('p',{class:'body-text'},typeof item.text==='string'?item.text:''),canApprove&&item.approved===true&&pill('Манера одобрена','green'),approve,remove);
    })):el('p',{class:'small-muted'},'Примеров пока нет.');
    return card('Какой стиль учитывается','◈',[
      pill(desired.some(item=>item.approved===true)?'Есть одобренные примеры':'Желаемый стиль нужно проверить','neutral'),
      el('div',{class:'grid-two profile-comparison'},el('div',{},el('h3',{},'Наблюдавшийся стиль'),examples(observed)),el('div',{},el('h3',{},'Желаемый стиль'),examples(desired,true))),
      notice('Одобренный пример задаёт манеру только в этом диалоге. Факты и обещания из примера не становятся разрешением сообщать их или действовать. Наблюдавшаяся история сама по себе не становится желаемым стилем.')]);
  }
  function adaptationCard(data={}){
    const adapt=data.adaptation;
    if(!adapt||typeof adapt.enabled!=='boolean')return null;
    const versions=list(adapt.versions).filter(item=>Number.isInteger(item.version)&&item.version>0&&item.version<adapt.version);
    const version=el('select',{'aria-label':'Версия профиля для отката'},versions.map(item=>el('option',{value:item.version},'Версия '+item.version)));
    const toggle=actionButton(adapt.enabled?'Отключить адаптацию':'Включить адаптацию','personalization.adaptation',{id:data.id,enabled:!adapt.enabled},revision(data),{},'secondary');
    const rollback=versions.length?actionButton('Вернуть эту версию','personalization.adaptation_rollback',()=>({id:data.id,version:Number(version.value)}),revision(data),{},'quiet'):null;
    for(const control of [toggle,rollback].filter(Boolean))guard(control,()=>!state.dirty,'Сначала сохраните изменения или обновите карточку.');
    return card('Адаптация к моей речи','◈',[pill((adapt.enabled?'Сбор включён':'Сбор выключен')+' · версия '+adapt.version,'neutral'),
      adaptationEvidenceCopy(adapt.evidence)&&notice(adaptationEvidenceCopy(adapt.evidence)),
      notice('Учитываются только подтверждённые ручные сообщения этого диалога. Это локальные примеры и числовые признаки, без обучения модели и отдельных запросов ИИ. При выключении новые примеры не собираются; сохранённый профиль остаётся.'),
      notice('Откат возвращает набор примеров. После правки или удаления исходного сообщения старые версии недоступны, чтобы не вернуть удалённый текст.'),toggle,
      versions.length&&field('Предыдущая версия',version),rollback]);
  }
  function feedbackControls(target,data,onSaved){
    if(!opaqueId(target))return null;
    return el('div',{class:'feedback-controls'},el('p',{class:'field-hint'},'Оцените только манеру. Эти кнопки не отправляют ответ собеседнику. «Использовать как образец» сохраняет именно этот текст как пример манеры, только если адаптация включена. При выключенной адаптации сохранится только оценка. Редактирование и одобрение сами по себе не обучают.'),el('div',{class:'button-group'},FEEDBACK_CHOICES.map(item=>{
      const control=actionButton(item.label,'draft.feedback',{id:target,tag:item.id},revision(data),{refresh:false,onResult:result=>{onSaved?.(result);ui.toast(result.message||'Оценка сохранена. Ответ ещё не отправлен.');}},'quiet small');
      guard(control,()=>!state.dirty,'Сначала сохраните правку ответа. Затем оцените его манеру.');return control;
    })));
  }
  function checkbox(label,value){const input=el('input',{type:'checkbox',checked:value===true});input.addEventListener('change',()=>{state.dirty=true;});return {input,node:el('label',{class:'recipient-choice'},input,el('span',{},label))};}
  function guard(node,check,message){node.addEventListener('click',event=>{if(!check()){event.stopImmediatePropagation();ui.toast(message);}},{capture:true});}
  function waitLabel(value){return Number.isInteger(value)&&value>=0?(value%60===0?`${value/60} мин`:`${value} сек`):'Не получено';}
  function modelSelector(value,{person=false,routes={}}={}){
    const choices=[...(person?[['inherit','Как в общих настройках']]:[]),['luna',replyModelName(routes.luna,'Стандартный')],['auto','Авто'],['sol',replyModelName(routes.sol,'Для сложных задач')]];
    const current=choices.some(([id])=>id===value)?value:person?'inherit':'auto';
    const input=el('select',{'aria-label':'Модель в стелсе'},choices.map(([id,label])=>el('option',{value:id,selected:id===current},label)));
    input.addEventListener('change',()=>{state.dirty=true;});
    return {input,node:field('Режим ответов в стелсе',input,'Авто выбирает режим по задаче. Стандартный и сложный режимы могут использовать одну модель; выбор не обещает разницу в цене. Справки, сводка и недавние реплики сохраняются в пределах бюджета. Ручной стёб использует отдельный Grok.')};
  }
  function overviewStealthCard(data,secretaryEnabled){
    const status=stealthOverview(data,secretaryEnabled);
    return card('Ответы людям','◐',[
      el('div',{class:'inline-actions'},pill(status.label,status.active?'green':'neutral')),
      el('p',{class:'field-hint'},status.description),status.known&&el('p',{class:'field-hint'},status.waitConfigured?`Общее ожидание: ${status.wait} от первого сообщения без вашего ответа. Личные настройки скорости могут отличаться.`:'Новые параметры скорости ещё не применены; пока действуют прежние таймеры.'),
      el('div',{class:'button-group stealth-actions'},linkButton('Манера общения','personalization','secondary'),stealthTimingButton())]);
  }
  function overviewApprovalCard(data){
    const status=approvalQueueState(data);
    return card('На согласовании','✓',[
      el('div',{class:'approval-overview'},el('strong',{class:'approval-count','aria-live':'polite'},status.label),el('p',{class:'body-text'},status.text)),
      linkButton('Проверить и отправить ответы','drafts','full')],null,'approval-card');
  }
  function renderPersonalization(data){
    if(!availability(data))return;
    if(opaqueId(data.id)){renderRecipient(data);return;}
    const global=data.global||{},enabled=checkbox('Учитывать мои настройки стиля',global.enabled);
    const model=modelSelector(global.stealth_model||data.stealth_model,{routes:data.reply_models});
    const generation=state.generation;
    const browser=createDialogBrowser({el,button,field,notice,
      isCurrent:()=>state.generation===generation,
      loadPage:filters=>ui.loadRecipientPage?.(filters)||Promise.resolve(data)},
      {initialPage:data,onOpen:person=>ui.openRecipient?.(person)});
    const save=actionButton('Сохранить общие настройки','personalization.global',()=>({enabled:enabled.input.checked,stealth_model:model.input.value}),revision(data),{},'');
    const recipients=list(data.recipients).filter(item=>opaqueId(item.id));
    replace(root,intro('Мой стиль','Настройте манеру общения, а важные решения оставьте за собой.','ОТВЕТЫ ОТ ВАШЕГО ИМЕНИ'),
      card('Общие правила','◐',[enabled.node,notice(data.stealth_only===true?'Стелс — единый формат ответов. Без постоянной подписи и представления; на прямой вопрос и при обсуждении личного участия помощник раскрывает свою роль.':'Формат ответов задаётся подключением помощника.'),
        el('details',{class:'details-disclosure'},el('summary',{},'Дополнительные настройки'),model.node),
        el('div',{class:'status-grid'},el('div',{class:'status-fact'},el('span',{},'Ждать моего ответа'),el('strong',{},waitLabel(global.stealth_wait_seconds)))),
        el('p',{class:'field-hint'},'Ожидание считается от первого сообщения, оставшегося без вашего ответа. Новые сообщения не запускают отсчёт заново.'),el('div',{class:'form-actions'},stealthTimingButton(),save)]),
      card('Выберите человека','◯',[browser.node,!global.enabled&&notice('Общие настройки персонализации выключены. У отдельных людей могут действовать личные настройки. Базовый формат ответов и уведомления о просьбах помочь сохраняются.')]),
      card('Как выбирается манера','✧',notice('«Авто» выбирает дружелюбный или деловой тон по смыслу разговора; официальный и организаторский — для соответствующей задачи. Флирт и стёб включаются только вручную для одного человека.')),
      linkButton('Черновики ответов','drafts','quiet'),linkButton('Личные факты и разрешения','privacy','secondary'));
  }
  function renderRecipient(data){
    const policy=data.policy||{},params=parameterEditor(policy.parameters),enabled=checkbox('Применять новые настройки к этому диалогу',policy.enabled);
    const model=modelSelector(policy.stealth_model_override||'inherit',{person:true,routes:data.reply_models});
    const ordinary=checkbox('Отвечать на повседневные сообщения',policy.authority?.ordinary_reply),walk=checkbox('Разрешать предложить прогулку без обещаний за меня',policy.authority?.propose_walk);
    let selected=policy.style||'auto',save;
    const picker=el('div',{class:'style-grid',role:'group','aria-label':'Стиль ответа'});
    const options=[{id:'auto',label:'Авто',description:'Подбирает обычную манеру по смыслу разговора.'},...STYLE_CHOICES];
    function select(value){selected=value;state.dirty=true;for(const child of picker.children)child.setAttribute('aria-pressed',String(child.dataset.style===value));save.textContent=['flirt','troll'].includes(value)?`Включить «${styleLabel(value)}» на 20 минут`:'Сохранить настройки';}
    for(const item of options)picker.append(button(el('span',{},el('strong',{},item.label),el('span',{class:'field-hint'},item.description)),()=>select(item.id),'secondary',{'aria-pressed':String(item.id===selected),'data-style':item.id}));
    save=actionButton(['flirt','troll'].includes(selected)?`Включить «${styleLabel(selected)}» на 20 минут`:'Сохранить настройки','personalization.configure',()=>({id:data.id,enabled:['flirt','troll'].includes(selected)?true:enabled.input.checked,style:selected,parameters:params.values(),authority:{ordinary_reply:ordinary.input.checked,propose_walk:walk.input.checked},manual_activation:['flirt','troll'].includes(selected),stealth_model:model.input.value}),revision(data),{},'');
    const special=specialStateCopy(policy);
    const stop=actionButton('Выключить особый режим','personalization.configure',{id:data.id,style:'auto',manual_activation:false},revision(data),{},'secondary');
    replace(root,intro(data.name||'Собеседник','Настройки действуют только в этой переписке.','МОЙ СТИЛЬ'),notice('Название карточки видно только вам. Оно не используется как имя в обращении к человеку.'),
      card('Манера ответа','◐',[enabled.node,model.node,picker,el('div',{class:'inline-actions'},pill(special.label,special.tone),['manual','stopped_context'].includes(policy.special_state)&&stop),el('p',{class:'field-hint'},special.text),
        policy.legacy_grok_expires_at&&notice('Прежний Grok включён до '+new Intl.DateTimeFormat('ru-RU',{timeZone:'Europe/Moscow',hour:'2-digit',minute:'2-digit'}).format(typeof policy.legacy_grok_expires_at==='number'?policy.legacy_grok_expires_at*1000:Date.parse(policy.legacy_grok_expires_at))+' МСК. Его состояние проверяется отдельно.'),
        el('details',{class:'details-disclosure'},el('summary',{},'Точная настройка тона'),params.node),
        el('details',{class:'details-disclosure'},el('summary',{},'Что можно делать без меня'),ordinary.node,walk.node,notice('Организация учёбы: можно отвечать по разрешённой информации. Выполнение заданий и выдача материалов — только после вашей проверки. Запись в календарь, подтверждение времени, финансовые решения и новые обязательства тоже требуют подтверждения. Тон не даёт дополнительных прав.')),
        el('div',{class:'form-actions'},save)]),
      policy.style==='auto'&&policy.category_style&&notice('Правило категории: '+styleLabel(policy.category_style)+'. Индивидуальный стиль имеет приоритет; категория не открывает личные факты.'),
      profileCard(data),adaptationCard(data),calibrationCard(data),
      linkButton('Скорость ответов для этого человека','timing/'+encodeURIComponent(data.id),'secondary'),linkButton('К диалогу','dialogs/'+encodeURIComponent(data.id),'secondary'),linkButton('Черновики ответов','drafts','quiet'),linkButton('Ко всем стилям','personalization','secondary'));
  }
  function calibrationCard(data){
    const calibration=data.calibration||{},view=calibrationState(calibration);
    if(view.complete)return card('Ситуации пройдены','✓',[notice('Ответы собраны. Проверьте желаемый стиль и примеры: завершение этой формы не означает, что ИИ уже обучился отвечать как вы.')]);
    if(!view.canAnswer)return card('Подстроить под меня','✧',notice('Ситуации пока не получены. Обновите раздел; прежние ответы не будут отправлены повторно.'));
    const text=trackedArea('',2000,'Напишите, как вы сами ответили бы в этой ситуации…');
    const submit=actionButton('Сохранить мой ответ','personalization.calibration_answer',()=>({id:data.id,text:text.value.trim()}),revision(data),{},'');
    guard(submit,()=>Boolean(text.value.trim())&&text.value.length<=2000,'Напишите свой ответ: от 1 до 2 000 символов.');
    return card('Подстроить под меня','✧',[pill(view.progress,'neutral'),notice('Это учебная ситуация, а не сообщение реального собеседника. Сначала — ваш свободный ответ; готовых вариантов нет.'),el('p',{class:'body-text'},calibration.question||calibration.situation),field('Ваш ответ',text,'Ответ останется примером только для этого диалога.'),
      el('div',{class:'form-actions'},view.canFinish&&actionButton('Завершить после этих ответов','personalization.calibration_finish',{id:data.id},revision(data),{},'secondary'),submit)]);
  }
  function renderDrafts(data){
    if(!availability(data))return;
    if(data.draft){renderDraft(data.draft);return;}
    const drafts=list(data.items||data.drafts).filter(item=>opaqueId(item.id)).sort((a,b)=>Number(draftPermissions(b).send)-Number(draftPermissions(a).send));
    const offset=Number.isInteger(data.offset)?data.offset:state.draftOffset||0;
    replace(root,intro('На согласовании','Проверьте получателя и весь текст. «Одобрить и отправить» сразу передаст этот ответ человеку.','ОТВЕТЫ ОТ ВАШЕГО ИМЕНИ'),
      Number.isInteger(data.pending_count)&&pill('Ожидают решения: '+data.pending_count,'neutral'),
      card('Ответы','✎',drafts.length?el('div',{},drafts.map(item=>{
        const copy=draftStateCopy(item.state||item.status),permissions=draftPermissions(item);
        return el('div',{class:'draft-row'},el('div',{class:'inline-actions'},el('h3',{},recipientLabel(item)),pill(copy.label,'neutral')),
          el('p',{class:'draft-preview body-text'},item.body||'Текст ещё готовится.'),item.blocked_reason&&notice(item.blocked_reason,'warn'),
          item.requires_verification_ack===true&&notice('Источник не проверен. Откройте ответ для отдельного подтверждения.','warn'),
          el('div',{class:'draft-actions'},permissions.send&&item.requires_verification_ack!==true&&draftSendButton(item,()=>({id:item.id}),result=>{
            renderDrafts({...data,pending_count:Math.max(0,(data.pending_count||0)-1),items:drafts.filter(row=>row.id!==item.id)});ui.toast(result.message||'Ответ отправлен');
          }),linkButton('Проверить / изменить','drafts/'+encodeURIComponent(item.id),'secondary'),permissions.reject&&actionButton('Отклонить','draft.reject',{id:item.id},revision(item),{},'quiet')));
      })):empty('Ответов на согласовании нет',offset?'Вернитесь к началу списка: очередь могла измениться.':'Здесь появятся ответы, которым нужна ваша проверка.')),
      el('div',{class:'bottom-actions'},offset>0&&button('К началу списка',()=>ui.loadDraftPage?.(0),'secondary'),data.has_more===true&&Number.isInteger(data.next_offset)&&data.next_offset>offset&&button('Следующие ответы',()=>ui.loadDraftPage?.(data.next_offset),'secondary')),
      linkButton('На главный экран','overview','quiet'),linkButton('Настройки манеры','personalization','secondary'));
  }
  function recipientLabel(draft){const username=typeof draft.recipient_username==='string'?draft.recipient_username.replace(/^@/,''):'';return (draft.recipient_name||'Выбранный собеседник')+(/^[A-Za-z0-9_]{5,32}$/.test(username)?' · @'+username:'');}
  function draftSendButton(draft,payload,onSent,reviewStillCurrent=()=>!state.dirty){
    return actionButton('Одобрить и отправить','draft.send',payload,revision(draft),{
      reviewedDraft:draft.requires_verification_ack!==true,
      reviewStillCurrent,
      confirmation:draft.requires_verification_ack===true?['Отправить без проверки источника?',`${recipientLabel(draft)}\n\n${draft.body||''}\n\nИсточник этого ответа не подтверждён. Отправить именно этот текст?`,'Разрешаю отправить']:undefined,
      refresh:false,onResult:result=>{
        if(result.delivery_state!=='sent'){ui.toast('Обновите очередь для проверки доставки. Повторно не отправляем.');renderDraft({...draft,state:'uncertain',can_edit:false,can_send:false,can_reject:false});return;}
        state.dirty=false;onSent(result);
      }},'');
  }
  function renderDraft(draft){
    const copy=draftStateCopy(draft.delivery_state==='sent'?'sent':draft.state||draft.status),permissions=draftPermissions(draft),text=trackedArea(draft.body||'',3500,'Текст ответа…');text.readOnly=!permissions.edit;
    const save=actionButton('Сохранить правку','draft.edit',()=>({id:draft.id,text:text.value.trim()}),revision(draft),{},'quiet');
    guard(save,()=>permissions.edit&&Boolean(text.value.trim())&&text.value.length<=3500,'Сначала проверьте текст: от 1 до 3 500 символов.');
    const acknowledgement=draft.requires_verification_ack===true?checkbox('Я понимаю, что источник не проверен, и разрешаю отправить показанный текст',false):null;
    // This acknowledgement is not an edit to the saved response.
    if(acknowledgement)acknowledgement.input.addEventListener('change',()=>{state.dirty=text.value!==(draft.body||'');});
    const send=draftSendButton(draft,()=>({id:draft.id,...(acknowledgement?.input.checked?{acknowledge_unverified_source:true}:{})}),result=>{
      state.dirty=false;renderDraft({...draft,state:'sent',delivery_state:'sent',warning:result.warning,can_edit:false,can_send:false,can_reject:false});ui.toast(result.message||'Ответ отправлен');
    },()=>!state.dirty&&text.value===(draft.body||'')&&(!acknowledgement||acknowledgement.input.checked));
    guard(send,()=>permissions.send&&!state.dirty&&text.value===(draft.body||'')&&(!acknowledgement||acknowledgement.input.checked),'Сохраните правку и проверьте текст; для непроверенного источника отметьте отдельное согласие.');
    replace(root,intro('Проверка ответа',recipientLabel(draft),'ПОЛУЧАТЕЛЬ И ТЕКСТ'),card('Текст для отправки','✎',[pill(copy.label,'neutral'),notice(copy.text),
      draft.warning==='sent_bookkeeping_incomplete'&&notice('Ответ уже отправлен. Не удалось полностью сохранить его состояние или историю. Повторная отправка заблокирована.','warn'),
      draft.feedback_saved&&copy.editable&&notice('Оценка манеры сохранена. Ответ ещё не отправлен.'),
      draft.blocked_reason&&notice(draft.blocked_reason,'warn'),draft.doc_verification==='unavailable'&&!acknowledgement&&notice('Документ ещё не проверен. Отправка неподтверждённого вывода недоступна.','warn'),
      field('Ответ',text,'Отправляется только этот текст. После правки сначала сохраните изменения.'),
      permissions.send&&acknowledgement&&notice('Документ или источник ещё не проверен. Не считайте вывод подтверждённым.','warn'),permissions.send&&acknowledgement?.node,
      el('div',{class:'draft-actions'},permissions.send&&send,permissions.edit&&save,permissions.reject&&actionButton('Отклонить','draft.reject',{id:draft.id},revision(draft),{},'secondary')),
      copy.editable&&feedbackControls(draft.id,draft,result=>renderDraft({...draft,...(result.draft||{}),feedback_saved:true})),linkButton('Настроить тон этого человека',opaqueId(draft.recipient_id)?'personalization/'+encodeURIComponent(draft.recipient_id):'personalization','secondary small')]),linkButton('К очереди ответов','drafts','quiet'),linkButton('На главный экран','overview','secondary'));
  }
  return {renderPersonalization,renderDrafts,renderDraft,overviewStealthCard,overviewApprovalCard,availability,parameterEditor,styles,profileCard,feedbackControls,calibrationCard};
}
