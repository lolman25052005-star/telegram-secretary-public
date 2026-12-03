/* Owner-only academic source controls. Raw messages never render here. */
const list=v=>Array.isArray(v)?v:[];
const text=(v,n)=>typeof v==='string'&&v.length<=n&&!v.includes('\0');
export const academicId=v=>typeof v==='string'&&/^[A-Za-z0-9_-]{1,256}$/.test(v);
const KINDS=['занятие','лекция','семинар','экзамен','зачет','пересдача','консультация','дедлайн','собрание','практика'];
const ERROR={network:'Нет связи с Telegram',flood_wait:'Telegram попросил подождать',access_denied:'Нет доступа к чату',history_gap:'Часть истории недоступна',storage_limit:'Достигнут предел хранения',sync_timeout:'Синхронизация не завершилась',unavailable:'Источник недоступен'};

export function academicReady(data){
  return data?.available===true&&Number.isSafeInteger(data.revision)&&data.revision>=0&&
    Array.isArray(data.sources)&&data.sources.length<=30&&data.sources.every(s=>academicId(s.id)&&academicId(s.destination_id)&&text(s.name,80)&&typeof s.enabled==='boolean'&&Array.isArray(s.publishers)&&s.publishers.length<=51)&&
    Array.isArray(data.catalog)&&data.catalog.length<=200&&data.catalog.every(i=>academicId(i.id)&&text(i.name,80)&&['channel','group','user'].includes(i.kind));
}

export function academicRule({groups='',courses='',subjects='',kinds=[]}={}){
  const values=s=>[...new Set(String(s).split(/[,\n]/).map(i=>i.trim()).filter(Boolean))];
  const result={groups:values(groups),courses:values(courses),subjects:values(subjects),kinds:[...new Set(kinds)]};
  if(!result.groups.length||result.groups.length>50||result.groups.some(v=>!/^\d{1,4}(?:-\d{1,4})?$/.test(v))||
      !result.courses.length||result.courses.length>8||result.courses.some(v=>!/^[1-8]$/.test(v))||
      !result.subjects.length||result.subjects.length>50||result.subjects.some(v=>!/^[а-яё -]{3,50}$/.test(v))||
      !result.kinds.length||result.kinds.some(v=>!KINDS.includes(v)))throw Error('academic_invalid_settings');
  return result;
}

export function academicSourcePayload(id,destination,enabled,rule,publishers=[],importHistory=false){
  if(!academicId(id)||!academicId(destination)||id===destination||typeof enabled!=='boolean'||!Array.isArray(publishers)||publishers.length>50||publishers.some(p=>!academicId(p))||rule&&!publishers.length)throw Error('academic_invalid_settings');
  if(typeof importHistory!=='boolean')throw Error('academic_invalid_settings');
  return {id,destination_id:destination,enabled,rule:rule||null,publisher_ids:[...new Set(publishers)],import_history:importHistory};
}

export function createAcademicViews(ui){
  const {el,button,card,intro,notice,field,linkButton,replace,root}=ui;
  const save=async(action,payload,revision)=>{
    try{await ui.saveAcademic(action,payload,revision);await ui.reloadAcademic();}
    catch(error){ui.notify?.('Не удалось сохранить. Обновите экран и проверьте поля; старые настройки сохранены.');}
  };
  const options=(items,selected)=>items.map(i=>el('option',{value:i.id,selected:i.id===selected},i.name));
  const sourceForm=(data,source=null)=>{
    const configured=!!source;
    const sourceSelect=el('select',{'aria-label':'Учебный источник',disabled:configured},...options(configured?[source]:data.catalog.filter(i=>i.kind!=='user'),source?.id));
    const destinations=data.catalog.filter(i=>i.destination_allowed===true||i.kind!=='user');
    if(source?.destination_allowed===true&&!destinations.some(i=>i.id===source.destination_id))destinations.push({id:source.destination_id,name:source.destination_name||'Выбранный чат'});
    const defaultDestination=source?.destination_id||destinations.find(i=>i.kind==='user'&&i.destination_allowed===true)?.id||destinations.find(i=>i.id!==sourceSelect.value)?.id;
    const destination=el('select',{'aria-label':'Куда передавать сообщения'},...options(destinations,defaultDestination));
    const enabled=el('input',{type:'checkbox',checked:!!source?.enabled,'aria-label':'Собирать новые сообщения'});
    const history=el('input',{type:'checkbox',checked:false,disabled:configured&&source.enabled,'aria-label':'Загрузить старую историю без пересылки'});
    const publishing=el('input',{type:'checkbox',checked:!!source?.rule,'aria-label':'Использовать организационные объявления в ответах'});
    const groups=el('input',{value:list(source?.rule?.groups).join(', '),maxlength:500,placeholder:'701-151, 701-152'});
    const courses=el('input',{value:list(source?.rule?.courses).join(', '),maxlength:30,placeholder:'3'});
    const subjects=el('textarea',{rows:2,maxlength:2500,placeholder:'биохимия, анатомия'},list(source?.rule?.subjects).join(', '));
    const kinds=KINDS.map(kind=>({kind,node:el('input',{type:'checkbox',checked:list(source?.rule?.kinds).includes(kind),'aria-label':kind})}));
    const publishers=list(source?.publishers).map(p=>({id:p.id,name:p.name,node:el('input',{type:'checkbox',checked:list(source?.publisher_ids).includes(p.id),'aria-label':p.name})}));
    const controls=el('div',{class:'form-stack'},field('Разрешённые группы',groups),field('Курсы',courses),field('Предметы (строчными буквами)',subjects),
      el('fieldset',{},el('legend',{},'Виды сведений'),...kinds.map(k=>el('label',{class:'recipient-choice'},k.node,k.kind))),
      el('fieldset',{},el('legend',{},'Кто может публиковать эти сведения'),...publishers.map(p=>el('label',{class:'recipient-choice'},p.node,p.name))));
    const update=()=>{controls.hidden=!publishing.checked;};publishing.addEventListener('change',update);update();
    const summary=source?.last_success?new Date(source.last_success*1000).toLocaleString('ru-RU',{timeZone:'Europe/Moscow'}):'Ещё не синхронизирован';
    return el('div',{class:'form-stack'},field('Источник',sourceSelect),
      el('label',{class:'recipient-choice'},enabled,'Собирать новые сообщения'),
      notice('По умолчанию сохраняются только сообщения после запуска отдельного сборщика. До первого запуска начальная позиция ещё не установлена. Медиафайлы не скачиваются.'),
      (!configured||!source.enabled)&&el('label',{class:'recipient-choice'},history,'Отдельно загрузить прежнюю историю в хранилище; не пересылать её в чат назначения'),
      configured&&el('p',{class:'field-hint'},'Последняя синхронизация: '+summary+(source.last_error?' · '+(ERROR[source.last_error]||'Нужна проверка'):'')),
      el('details',{class:'details-disclosure'},el('summary',{},'Дополнительно: копирование в другой чат'),field('Чат назначения',destination),
        notice('Копирование работает, только если отдельно включён режим отправки у сборщика. При сборе только для чтения сюда ничего не отправляется. Назначение — ваше «Избранное», группа или канал; личные чаты других людей запрещены. Источник и назначение должны различаться.')),
      el('details',{class:'details-disclosure'},el('summary',{},'Дополнительно: фильтр организационных объявлений'),
        el('label',{class:'recipient-choice'},publishing,'Разрешить организационную справку'),controls,
        notice('Этот дополнительный фильтр выделяет структурированные объявления по группам, предметам и авторам. Доступ к переписке для ответов настраивается отдельно ниже. Авторы появятся после первого сбора.')),
      button(configured?'Сохранить источник':'Добавить источник',()=>{
        try{
          const rule=publishing.checked?academicRule({groups:groups.value,courses:courses.value,subjects:subjects.value,kinds:kinds.filter(k=>k.node.checked).map(k=>k.kind)}):null;
          void save('academic.source_save',academicSourcePayload(sourceSelect.value,destination.value,enabled.checked,rule,publishers.filter(p=>p.node.checked).map(p=>p.id),history.checked),data.revision);
        }catch(error){ui.notify?.('Проверьте источник, назначение, группы, предметы и выбранных авторов.');}
      },'primary'),configured&&button('Удалить сохранённый источник',async()=>{
        if(source.enabled){ui.notify?.('Сначала выключите сбор и сохраните настройку.');return;}
        if(await ui.confirm('Удалить источник?','Сохранённые сообщения, справка и разрешения этого источника будут удалены. Уже переданные копии останутся в чате назначения.','Удалить'))void save('academic.source_delete',{id:source.id},data.revision);
      },'quiet'));
  };
  function recipientPicker(){
    const area=el('div'),query=el('input',{type:'search',maxlength:100,placeholder:'Имя или @тег','aria-label':'Человек для учебной справки'});
    let ticket=0;
    const load=async()=>{const revision=++ticket;try{
      const page=await ui.loadAcademicRecipients(query.value.trim());if(revision!==ticket||!area.isConnected)return;
      area.replaceChildren(...list(page?.recipients).slice(0,30).map(p=>button(p.name||p.username||'Собеседник',()=>ui.openAcademicRecipient(p.id),'secondary')));
      if(!area.childNodes.length)area.append(notice('Не найдено. Выберите точный аккаунт через «Люди и категории».'));
    }catch(error){area.replaceChildren(notice('Список людей пока недоступен.','warn'));}};
    return el('div',{class:'form-stack'},field('Кому разрешить учебную справку',query),button('Найти человека',load,'secondary'),area);
  }
  function renderAcademic(data){
    if(!academicReady(data)){replace(root,intro('Учебные источники',''),card('Сбор выключен','◯',notice(data?.message||'Нужно отдельное подключение Telegram. Ни один учебный чат сейчас не выбран.')),linkButton('К настройкам','settings','quiet'));return;}
    const cards=data.sources.map(source=>el('details',{class:'card settings-group'},el('summary',{},el('strong',{},source.name),el('span',{class:'field-hint'},source.enabled?(source.last_error?'Сбор включён · нужна проверка':'Сбор включён'):'Сбор выключен')),el('div',{class:'settings-group-content'},sourceForm(data,source))));
    if(data.catalog.some(i=>i.kind!=='user'))cards.push(el('details',{class:'card settings-group'},el('summary',{},el('strong',{},'Добавить учебный чат'),el('span',{class:'field-hint'},'Выбрать источник и включить сбор')),el('div',{class:'settings-group-content'},sourceForm(data))));
    else cards.push(card('Каталог чатов','◯',notice('Каталог пока пуст. После входа владельца обновите список чатов отдельным клиентом сбора.')));
    let access=recipientPicker();
    if(data.recipient){
      const chosen=new Set(data.recipient.source_ids),sourceBoxes=data.sources.filter(s=>s.enabled&&s.rule).map(s=>({id:s.id,node:el('input',{type:'checkbox',checked:chosen.has(s.id),'aria-label':s.name}),name:s.name}));
      const historicalChosen=new Set(list(data.recipient.historical_sources));
      const historicalBoxes=list(data.historical_catalog).map(s=>({id:s.id,name:s.name,node:el('input',{type:'checkbox',checked:historicalChosen.has(s.id),'aria-label':'Исторический архив: '+s.name})}));
      const groups=el('input',{value:list(data.recipient.groups).join(', '),maxlength:500,placeholder:'701-151'}),courses=el('input',{value:list(data.recipient.courses).join(', '),maxlength:30,placeholder:'3'});
      access=el('div',{class:'form-stack'},notice('Здесь задаётся дополнительный доступ только этому человеку. Разрешения категории действуют отдельно.'),
        ...sourceBoxes.map(s=>el('label',{class:'recipient-choice'},s.node,s.name)),field('Группы',groups),field('Курсы',courses),
        notice('Исторические архивы разрешаются отдельно. Их актуальность не подтверждена; разрешение на живые источники их не открывает.'),
        ...historicalBoxes.map(s=>el('label',{class:'recipient-choice'},s.node,s.name)),
        button('Сохранить доступ',()=>void save('academic.access_save',{recipient:data.recipient.id,source_ids:sourceBoxes.filter(s=>s.node.checked).map(s=>s.id),
          groups:groups.value.split(',').map(s=>s.trim()).filter(Boolean),courses:courses.value.split(',').map(s=>s.trim()).filter(Boolean),historical_sources:historicalBoxes.filter(s=>s.node.checked).map(s=>s.id)},data.revision),'primary'),
        button('Убрать личное разрешение',()=>void save('academic.access_save',{recipient:data.recipient.id,source_ids:[],groups:[],courses:[],historical_sources:[]},data.revision),'quiet'),recipientPicker());
    }
    const choices=data.sources.filter(s=>s.enabled),categories=list(data.category_access).filter(c=>academicId(c.id)&&text(c.name,80)&&Array.isArray(c.source_ids));
    let categoryAccess=null;
    if(Array.isArray(data.category_access)){
      if(categories.length){
        const category=el('select',{'aria-label':'Категория с учебным доступом'},...options(categories,categories.find(c=>c.name.trim().toLocaleLowerCase('ru')==='студенты')?.id||categories[0].id));
        const boxes=choices.map(s=>({id:s.id,name:s.name,node:el('input',{type:'checkbox','aria-label':'Разрешить категории: '+s.name})}));
        const update=()=>{const selected=new Set(categories.find(c=>c.id===category.value)?.source_ids||[]);boxes.forEach(s=>{s.node.checked=selected.has(s.id);});};category.addEventListener('change',update);update();
        categoryAccess=card('Кому доступны учебные переписки','◯',[
          field('Категория людей',category,'Например, «Студенты». Выберите чаты и сохраните один раз для всей категории.'),
          ...boxes.map(s=>el('label',{class:'recipient-choice'},s.node,s.name)),
          !choices.length&&notice('Сначала включите сбор хотя бы одного учебного чата.'),
          el('div',{class:'button-group'},button('Выбрать все чаты',()=>boxes.forEach(s=>{s.node.checked=true;}),'quiet',{disabled:!choices.length}),button('Сохранить доступ категории',()=>void save('academic.category_access_save',{category_id:category.value,source_ids:boxes.filter(s=>s.node.checked).map(s=>s.id)},data.revision),'primary')),
          el('p',{class:'field-hint'},'Секретарь сможет использовать сообщения выбранных чатов в ответах подтверждённым участникам этой категории. Изменение состава категории меняет доступ. Чтобы отозвать его, снимите все отметки и сохраните.'),linkButton('Изменить состав категории','contacts','quiet')]);
      }else categoryAccess=card('Доступ студентов','◯',[notice('Создайте категорию «Студенты» и добавьте в неё нужных людей.'),linkButton('Люди и категории','contacts','secondary')]);
    }
    let ownerAccess=null;
    if(Array.isArray(data.owner_source_ids)){
      const chosen=new Set(data.owner_source_ids),boxes=choices.map(s=>({id:s.id,node:el('input',{type:'checkbox',checked:chosen.has(s.id),'aria-label':'Для моих вопросов: '+s.name}),name:s.name}));
      ownerAccess=el('details',{class:'card settings-group'},el('summary',{},el('strong',{},'Для моих вопросов секретарю'),el('span',{class:'field-hint'},'Какие учебные переписки использовать в ваших ответах')),el('div',{class:'settings-group-content'},
        ...boxes.map(s=>el('label',{class:'recipient-choice'},s.node,s.name)),button('Сохранить для моих вопросов',()=>void save('academic.owner_access_save',{source_ids:boxes.filter(s=>s.node.checked).map(s=>s.id)},data.revision),'primary')));
    }
    replace(root,intro('Учебные чаты','Собирайте обновления и разрешайте справку сразу всей категории «Студенты».'),
      categoryAccess,ownerAccess,
      notice(data.note),card('Состояние','◷',[el('p',{},`Сохранено: ${data.raw_count||0}. Организационных объявлений: ${data.facts_count||0}.`),
        el('p',{class:'field-hint'},`В очереди: ${data.outbox?.queued||0}. Подтверждённо передано: ${data.outbox?.sent||0}. Неизвестный результат: ${data.outbox?.uncertain||0}.`),notice('Сбор и поиск не вызывают ИИ. Хранение использует место сервера; выдержки в ответе учитываются в общем бюджете контекста.')]),
      ...cards,el('details',{class:'card settings-group',open:!!data.recipient},el('summary',{},el('strong',{},'Дополнительно: доступ одному человеку'),el('span',{class:'field-hint'},'Отдельные разрешения на объявления и исторический архив')),el('div',{class:'settings-group-content'},access)),linkButton('К настройкам','settings','quiet'));
  }
  return {renderAcademic};
}
