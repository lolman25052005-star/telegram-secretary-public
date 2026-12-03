/* Synthetic demonstration only. Exclude this file from the production allowlist. */
import {ApiError, isDemoLocation, requestId} from './api.mjs';
import {parametersFrom} from './personalization.mjs';
const clone=value=>structuredClone(value);
function demoDriveSource(url){
  // Presentation metadata only: the demo never fetches this URL or its redirects.
  // Actual source and redirect enforcement remains entirely on the live server.
  const host=url.hostname.toLowerCase().replace(/\.$/,'');let path;
  try{path=decodeURIComponent(url.pathname).toLowerCase();}catch{return true;}
  return ['drive.google.com','docs.google.com','drive.usercontent.google.com','drive.googleapis.com'].includes(host)
    ||['googleusercontent.com','googledrive.com'].some(domain=>host===domain||host.endsWith('.'+domain))
    ||['www.googleapis.com','content.googleapis.com'].includes(host)&&/^\/(?:download\/)?drive\//.test(path);
}
export function demoCalendarWindow(view='week',now=new Date()){
  const parts=Object.fromEntries(new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/Moscow',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(now).map(part=>[part.type,part.value]));
  const day=`${parts.year}-${parts.month}-${parts.day}`;const start=Date.parse(day+'T00:00:00+03:00');
  return {date:day,view:view==='today'?'today':'week',start,end:start+(view==='today'?1:7)*86400000};
}
const date=(day,hour,minute=0)=>new Date(demoCalendarWindow().start+day*86400000+hour*3600000+minute*60000).toISOString();
const delay=()=>new Promise(resolve=>setTimeout(resolve,160));
const DESTRUCTIVE=new Set(['context.clear','dialog.context_clear','dialog.memory_clear','dialogs.hide','dialog.grok_start','calendar.confirm','calendar.reject','storage.delete','privacy.fact_delete','draft.send','contact.category_delete','assistant_chat_clear']);
export class DemoClient {
  constructor(){
    if(!isDemoLocation(globalThis.location))throw new ApiError('forbidden','Демонстрация разрешена только локально.');
    this.revision=1;this.hidden=false;this.confirmations=new Map();this.savedContext={personal:'Предпочитаю короткие ответы и конкретные шаги. Учусь и работаю над личными проектами.',business:'Рабочие встречи предпочитаю планировать на вторую половину дня.'};
    this.settings={enabled:true,model:'auto',owner_model:'auto',reply_models:{luna:'claude-opus-5-5',sol:'claude-fable-5-1'},reply_effort:'auto',notifications_enabled:true,summary_schedule:['06:00','15:00','21:00'],reply_delay_seconds:6,owner_pause_seconds:900,status:{google_ready:true,grok_ready:true}};
    this.assistantChat={available:true,revision:1,messages:[],busy:false,context_pairs_used:0,context_pairs_total:0,history_limit_pairs:20};
    this.files=[{id:'demo_report_file',name:'Переписка — 6 октября.pdf',kind:'report',bytes:82431,created_at:date(0,15),can_delete:true},{id:'demo_temp_file',name:'Временный файл обработки',kind:'temp',bytes:12300,created_at:date(0,12),can_delete:true}];
    this.exportCopies=[
      {name:'Учебная группа',created_at:Date.parse(date(-1,12))/1000,status:'sent',parts:2,bytes:0},
      {id:'demo_cancelled_export',name:'Учебная группа',created_at:Date.parse(date(-3,12))/1000,status:'cancelled',parts:1,bytes:16384}];
    this.libraryFiles=[{id:'demo_asset_text',dialog:'demo_elena',name:'План семинара.txt',mime_type:'text/plain',size:2310,source:'telegram',status:'stored',text:'',preview:'',created_at:date(0,10),can_read:true,can_send:true},
      {id:'demo_asset_photo',dialog:'demo_elena',name:'Расписание.jpg',mime_type:'image/jpeg',size:58413,source:'telegram',status:'text_ready',text:'[Изображение: автоматическое описание]\nДемонстрационное расписание: семинар в 10:00.',preview:'Демонстрационное расписание: семинар в 10:00.',created_at:date(0,9),can_read:false,can_send:true},
      {id:'demo_asset_missing',dialog:'demo_danil',name:'Видеокружок — сохранённая расшифровка',mime_type:'video/mp4',size:0,source:'telegram',status:'text_only',text:'Синтетическая расшифровка. Сам видеофайл не сохранён.',preview:'Сам видеофайл не сохранён.',created_at:date(-1,11),can_read:false,can_send:false},
      {id:'demo_asset_gmail',name:'План встречи.txt',mime_type:'text/plain',size:420,source:'gmail',status:'registered',text:'',preview:'Вложение демонстрационного письма',created_at:date(0,8),can_read:true,can_send:true}];
    this.privacy={recipients:[{id:'demo_elena',name:'Елена Смирнова',username:'elena_demo',stealth:false,trusted_group:'classmate',custom_style:'Отвечай коротко и по делу.'},{id:'demo_danil',name:'Даниил Кузнецов',username:'danil_demo',stealth:true,trusted_group:'friend',custom_style:'Общайся спокойно и неформально.'}],facts:[{id:'demo_fact_1',label:'Время для звонков',text:'Удобно звонить после 18:00 по будням.',level:'selected',allowed_recipient_ids:['demo_danil']}]};
    this.personalGlobal={enabled:true,global_stealth:true,stealth_model:'sol',normal_wait_seconds:300,stealth_wait_seconds:120,signature_enabled:false};
    this.timing={revision:1,configured:false,global:{auto_enabled:true,normal_wait_seconds:300,stealth_wait_seconds:120,normal_owner_pause_seconds:0,stealth_owner_pause_seconds:0,burst_seconds:6},recipients:{}};
    this.personalPolicies=Object.fromEntries(this.privacy.recipients.map(person=>[person.id,{id:person.id,name:person.name,policy:{enabled:true,style:'auto',parameters:parametersFrom(),authority:{ordinary_reply:true,propose_walk:true},special_state:'off'},calibration:{round:0,can_finish:false,complete:false,question:'Знакомый предлагает встретиться, но время ещё не обсудили. Как бы вы ответили?'},observed_examples:[],desired_examples:[]}]));
    for(const item of Object.values(this.personalPolicies))item.adaptation={enabled:true,version:2,versions:[{version:2,reason:'synthetic_demo'},{version:1,reason:'synthetic_demo'}],minimum_samples:5,maximum_samples:200,maximum_versions:20,method:'local_examples_and_numeric_traits'};
    this.replyDrafts=[{id:'demo_reply_1',recipient_id:'demo_elena',recipient_name:'Елена · учебный проект',body:'Давай сначала сверим время. Когда тебе удобно обсудить материалы?',state:'ready',can_edit:true,can_send:true,can_reject:true},{id:'demo_reply_2',recipient_id:'demo_danil',recipient_name:'Даниил · договорённость',body:'Нужно уточнить основание перед ответом.',state:'ready',can_edit:true,can_send:true,can_reject:true,requires_verification_ack:true,doc_verification:'unavailable',owner_reviewed_unverified:false}];
    this.connections=[{id:'gmail',name:'Gmail',address:'alex@example.com',status:'ready'},{id:'yandex',name:'Яндекс',address:'alex@example.org',status:'ready'},{id:'university',name:'Университет',address:'alex@university.example',status:'ready'}];
    this.dialogs=[{id:'demo_elena',name:'Елена Смирнова',username:'elena_demo',model:'auto',excluded:false,grok_style:'normal',grok_expires_at:null,context:'Обсуждаем совместный учебный проект. Нужны конкретные сроки.',memory:'Согласовали структуру презентации. Елена подготовит материалы, встреча для обсуждения запланирована на завтра.',message_count:42,updated_at:date(0,10,14),revision:1},
      {id:'demo_danil',name:'Даниил Кузнецов',username:'danil_demo',model:'luna',excluded:false,grok_style:'mock',grok_expires_at:new Date(Date.now()+15*60000).toISOString(),context:'Друг; обсуждаем поездку на выходных.',memory:'Обсуждаем маршрут и удобное время выезда. Окончательное решение ещё не принято.',message_count:28,updated_at:date(0,9,42),revision:1},
      {id:'demo_maxim',name:'Максим',username:'maxim_demo',model:'auto',excluded:true,grok_style:'normal',context:'',memory:'',message_count:7,updated_at:date(-1,19,10),revision:1}];
    this.mail=[{id:'demo_letter_1',source:'university',sender:'Учебный отдел <study@university.example>',recipient:'alex@university.example',subject:'Расписание семинаров на следующую неделю',received_at:date(0,9,35),snippet:'Обновлённое расписание и аудитории. Первый семинар — во вторник в 10:00.',body:'Добрый день!\n\nНаправляем обновлённое расписание семинаров на следующую неделю.\n\nВо вторник: 10:00–11:30, аудитория 204.\nВ четверг: 14:00–15:30, аудитория 312.\n\nКо вторнику подготовьте краткий разбор выбранной темы и два вопроса для обсуждения. Подтверждать получение письма не нужно.\n\nС уважением,\nУчебный отдел',attachments_count:0},
      {id:'demo_letter_2',source:'gmail',sender:'Елена <elena@example.com>',recipient:'alex@example.com',subject:'Материалы для нашего проекта',received_at:date(0,8,50),snippet:'Черновик структуры готов. Предлагаю обсудить два варианта вступления.',body:'Привет!\n\nПодготовила черновик структуры проекта. Предлагаю обсудить два варианта вступления и выбрать один до среды.\n\nПервый вариант — начать с короткого примера. Второй — с постановки проблемы. Мне ближе первый.\n\nСозвонимся завтра?',attachments_count:1},
      {id:'demo_letter_3',source:'yandex',sender:'Книжный клуб <club@example.org>',recipient:'alex@example.org',subject:'Встречаемся в субботу',received_at:date(-1,18,20),snippet:'В эту субботу обсуждаем новую книгу. Начало в 16:00.',body:'Здравствуйте!\n\nНапоминаем о встрече книжного клуба в субботу в 16:00.\nМесто: библиотека, зал 2.\n\nВозьмите с собой книгу и один вопрос, который хотели бы обсудить. Участие свободное.',attachments_count:0}];
    this.events=[{id:'demo_event_1',title:'Обсуждение учебного проекта',start:date(0,15),end:date(0,16),location:'Онлайн',all_day:false},{id:'demo_event_2',title:'Время для личных задач',start:date(1,11),end:date(1,12,30),location:'',all_day:false},{id:'demo_event_3',title:'Книжный клуб',start:date(3,16),end:date(3,17,30),location:'Библиотека, зал 2',all_day:false}];
    this.proposals=[{id:'demo_proposal_1',title:'Созвон с Еленой',start:date(1,15),end:date(1,15,30),location:'Онлайн',description:'Обсудить вступление и распределить оставшиеся задачи.',status:'awaiting',availability:'free',revision:1,duration_proposed:true}];
    this.events[0].description='Обсудить два варианта вступления.\nРаспределить оставшиеся задачи и согласовать дату готовности.';
    this.dialogs[0].memory_recent=[{role:'human',text:'Я подготовила два варианта вступления.',voice:false},{role:'owner',text:'Давай обсудим завтра после обеда.',voice:false},{role:'human',text:'Хорошо, в три мне удобно. Принесу оба черновика.',voice:true}];
    const stamp=Math.floor(Date.now()/1000);this.journal=[{id:'demo_summary_1',kind:'summary',created_at:stamp-1800,updated_at:stamp-1790,status:'ready',truncated:false,preview:'Елена · учебный проект. Подготовила два варианта вступления.',text:'Елена · учебный проект\nПодготовила два варианта вступления. Обсуждение завтра в 15:00.\n\nДаниил · поездка\nМаршрут ещё обсуждается.\n\nЭто вымышленные демонстрационные данные.'},{id:'demo_notice_1',kind:'edit',created_at:stamp-900,updated_at:stamp-895,status:'uncertain',truncated:false,preview:'Демонстрация изменения: встреча перенесена на 15:30.',text:'Демонстрация изменения сообщения\nБыло: встречаемся в 15:00.\nСтало: встречаемся в 15:30.\n\nДоставка в Telegram не подтверждена. Реальных сообщений этот пример не отправлял.'}];
  }
  contactData(){
    if(this.contacts)return;
    this.contactCategories=[{id:'demo_category_students',name:'Учебная группа',style:'business',priority:100},{id:'demo_category_personal',name:'Личные контакты',style:'auto',priority:80}];
    this.privacy.recipients=this.privacy.recipients.map(person=>({...person,connection_id:'demo_connection',connection_label:'Личный аккаунт',pending:false,contact_id:'contact_'+person.id}));
    this.privacy.recipients.push({id:'demo_pending',name:'Мария Лесная',username:'maria_example',connection_id:'demo_connection',connection_label:'Личный аккаунт',pending:true,contact_id:'contact_pending',stealth:false,trusted_group:'none',custom_style:''});
    this.privacy.facts=this.privacy.facts.map(fact=>({...fact,connection_id:'demo_connection'}));
    this.contacts=[...this.privacy.recipients.map(person=>({id:person.contact_id,name:person.name,username:person.username,link_state:person.pending?'selected':'bound',...(person.pending?{}:{dialog_id:person.id}),category_ids:person.pending?[]:['demo_category_personal'],privacy_recipients:[{id:person.id,label:'Личный аккаунт',pending:person.pending}]})),
      {id:'contact_imported',name:'Тёзка из адресной книги',username:'',link_state:'unlinked',category_ids:[],privacy_recipients:[]},
      ...Array.from({length:32},(_,index)=>({id:'contact_sample_'+index,name:'Тестовый контакт '+String(index+1).padStart(2,'0'),username:'sample_person_'+index,link_state:index%2?'identified':'unlinked',category_ids:index%3?[]:['demo_category_students'],privacy_recipients:[]}))];
    this.contacts.forEach(person=>{if(person.dialog_id)person.voice_reply={available:true,enabled:false,revision:0};});
  }
  async get(path){await delay();this.contactData();const url=new URL(path,'http://localhost');const id=url.searchParams.get('id');let result;
    if(url.pathname==='/bootstrap')result={owner:{name:'Алексей'},status:{...this.settings.status,enabled:this.settings.enabled,model:this.settings.model,updated_at:new Date().toISOString()},counts:{dialogs:this.hidden?0:this.dialogs.length,mail:this.mail.length,events:this.events.length},capabilities:{ask:true,summaries:true,notifications:true,mail_summary:true,calendar_create:true,export:true,grok:true,privacy:true,storage:true,archive:true},connections:this.connections,dialogs:this.hidden?[]:this.dialogs,mail:this.mail,events:this.events};
    else if(url.pathname==='/dialogs'){if(id)result={dialog:this.dialogs.find(item=>item.id===id)};else{const query=url.searchParams.get('query');result={items:query?this.dialogs.filter(item=>item.username===query.replace(/^@/,'')):this.hidden?[]:this.dialogs,has_more:false,offset:0,can_restore:this.hidden};if(url.searchParams.get('view')==='active'){result.items=result.items.filter(item=>item.grok_style!=='normal'&&new Date(item.grok_expires_at)>new Date());result.can_clear=false;result.can_restore=false;}const search=(url.searchParams.get('search')||'').trim().replace(/^@/,'').toLocaleLowerCase('ru');if(search)result.items=result.items.filter(item=>`${item.name} ${item.username||''}`.toLocaleLowerCase('ru').includes(search));result.total=result.items.length;result.offset=Number(url.searchParams.get('offset')||0);result.has_more=result.total>result.offset+20;result.items=result.items.slice(result.offset,result.offset+20);result.search=url.searchParams.get('search')||'';}}
    else if(url.pathname==='/mail'){const source=url.searchParams.get('source');result=id?{mail:this.mail.find(item=>item.id===id)}:{items:this.mail.filter(item=>!source||source==='all'||item.source===source),sources:this.connections,checked_at:new Date().toISOString(),status:'ready'};}
    else if(url.pathname==='/calendar'){
      const window=demoCalendarWindow(url.searchParams.get('view'));
      const events=this.events.filter(item=>{const start=Date.parse(item.all_day?item.start+'T00:00:00+03:00':item.start),end=Date.parse(item.all_day?item.end+'T00:00:00+03:00':item.end);return start<window.end&&end>window.start;});
      result=id?{event:this.events.find(item=>item.id===id)}:{events:events.slice(0,30),proposals:this.proposals,timezone:'Europe/Moscow',date:window.date,view:window.view,limited:events.length>=30};
    }
    else if(url.pathname==='/status')result={...this.settings,status:{...this.settings.status,database:'ready',pending_messages:4,media_files:0,media_limited:false,owner_ask:'enabled',voice:'enabled',change_notifications:'configured',checked_at:new Date().toISOString()}};
    else if(url.pathname==='/journal'){const scope=url.searchParams.get('scope');const items=this.journal.filter(item=>(item.kind==='summary')===(scope==='summaries'));result=id?{item:items.find(item=>item.id===id)}:{items,limit:100,retention_days:30};}
    else if(url.pathname==='/settings')result={...this.settings,stealth_only:true,connections:this.connections,wait_for_owner:this.timing.configured||this.personalGlobal.enabled,global_stealth:true,normal_wait_seconds:this.timing.global.normal_wait_seconds,stealth_wait_seconds:this.timing.global.stealth_wait_seconds,normal_owner_pause_seconds:this.timing.global.normal_owner_pause_seconds,stealth_owner_pause_seconds:this.timing.global.stealth_owner_pause_seconds,owner_pause_seconds:this.timing.global.stealth_owner_pause_seconds,reply_delay_seconds:this.timing.global.burst_seconds};
    else if(url.pathname==='/contacts'){
      const query=(url.searchParams.get('query')||'').replace(/^@/,'').toLocaleLowerCase('ru'),category=url.searchParams.get('category'),offset=Number(url.searchParams.get('offset')||0),uncategorized=url.searchParams.get('uncategorized')||'0';
      if(!['0','1'].includes(uncategorized)||uncategorized==='1'&&(id||category))throw new ApiError('invalid_request','Проверьте фильтр контактов.');
      const items=this.contacts.filter(person=>id?person.id===id:(!query||`${person.name} ${person.private_label||''} ${person.username}`.toLocaleLowerCase('ru').includes(query))&&(!category||person.category_ids.includes(category))&&(uncategorized!=='1'||person.category_ids.length===0));
      result={items:items.slice(offset,offset+30),total:items.length,offset,limit:30,next_offset:items.length>offset+30?offset+30:null,categories:this.contactCategories.map(category=>({...category,count:this.contacts.filter(person=>person.category_ids.includes(category.id)).length}))};
    }
    else if(url.pathname==='/privacy'){
      const query=(url.searchParams.get('query')||'').replace(/^@/,'').toLocaleLowerCase('ru'),offset=Number(url.searchParams.get('offset')||0),connection=url.searchParams.get('connection');
      const people=this.privacy.recipients.map(person=>({...person,available_fact_ids:this.privacy.facts.filter(fact=>fact.connection_id===person.connection_id).map(fact=>fact.id)}));
      const matching=people.filter(person=>id?person.id===id:(!connection||connection===person.connection_id)&&(!query||`${person.name} ${person.private_label||''} ${person.username}`.toLocaleLowerCase('ru').includes(query)));
      result={connections:[{id:'demo_connection',label:'Личный аккаунт'}],facts:this.privacy.facts.map(fact=>({...fact,selected_recipients:people.filter(person=>fact.allowed_recipient_ids.includes(person.id))})),recipients:matching.slice(offset,offset+30),total:matching.length,offset,limit:30,next_offset:matching.length>offset+30?offset+30:null};
    }
    else if(url.pathname==='/timing'){
      const person=id?this.dialogs.find(item=>item.id===id):null;if(id&&!person)throw new ApiError('stale','Собеседник недоступен.');
      const entry=id?this.timing.recipients[id]:null,overrides=id?(entry?.values||{auto_enabled:null,normal_wait_seconds:null,stealth_wait_seconds:null,normal_owner_pause_seconds:null,stealth_owner_pause_seconds:null,burst_seconds:null}):null;
      const effective=Object.fromEntries(Object.entries(this.timing.global).map(([key,value])=>[key,overrides?.[key]??value]));
      effective.auto_enabled=this.timing.global.auto_enabled&&effective.auto_enabled;effective.mode='stealth';
      const configured=this.timing.configured||this.personalGlobal.enabled||Boolean(entry);
      result={available:true,ready:true,stealth_only:true,...(id?{id,name:person.name}:{}),revision:id?entry?.revision||0:this.timing.revision,global_revision:this.timing.revision,configured,global:this.timing.global,overrides,effective:{...effective,wait_for_owner:configured,legacy_timing:!configured},limits:{wait_min:0,wait_max:3600,wait_step:1,burst_min:0,burst_max:60,burst_step:1},blocked_by_emergency_pause:!this.settings.enabled};
    }
    else if(url.pathname==='/personalization'){
      if(id){const item=this.personalPolicies[id];if(!item)throw new ApiError('stale','Собеседник недоступен.');const ids=this.contacts.find(person=>person.dialog_id===id)?.category_ids||[];const rule=this.contactCategories.filter(category=>ids.includes(category.id)&&category.style!=='auto').sort((a,b)=>b.priority-a.priority||a.id.localeCompare(b.id))[0];const categoryStyle=rule?.style||'auto';result={available:true,ready:true,...item,policy:{...item.policy,category_style:categoryStyle,effective_style:item.policy.style==='auto'?categoryStyle:item.policy.style,stealth_model:item.policy.stealth_model_override||this.personalGlobal.stealth_model,stealth_model_override:item.policy.stealth_model_override??null}};}
      else result={available:true,ready:true,stealth_only:true,global:{...this.personalGlobal,global_stealth:true,signature_enabled:false,normal_wait_seconds:this.timing.global.normal_wait_seconds,stealth_wait_seconds:this.timing.global.stealth_wait_seconds,timing_auto_enabled:this.timing.global.auto_enabled,timing_configured:this.timing.configured||this.personalGlobal.enabled},stealth_model:this.personalGlobal.stealth_model,stealth_model_ready:true,recipients:Object.values(this.personalPolicies).map(item=>({id:item.id,name:item.name,...item.policy}))};
    }
    else if(url.pathname==='/drafts'){
      const items=this.replyDrafts.map(item=>({...item,revision:this.revision}));const draft=id?items.find(item=>item.id===id):null;if(id&&!draft)throw new ApiError('stale','Черновик недоступен.');
      const pending=items.filter(item=>item.state==='ready');
      result={available:true,ready:true,...(id?{draft}:{items:pending,pending_count:pending.length,offset:0,has_more:false,next_offset:null})};
    }
    else if(url.pathname==='/academic')result={available:false,ready:false,enabled:false,sources:[],catalog:[],message:'Демонстрация: отдельный Telegram-клиент не подключён. Учебные чаты не выбраны, сбор и пересылка выключены.'};
    else if(url.pathname==='/exports')result={available:false,catalog:[],chats:[],jobs:[]};
    else if(url.pathname==='/assistant_chat')result=this.assistantChat;
    else if(url.pathname==='/archive')result={messages:385,imported_messages:240,recipients:this.privacy.recipients.map(item=>({id:item.id,name:item.name,username:item.username})),max_import_bytes:16*1024*1024,max_import_records:5000,note:'Вымышленный архив: новые сообщения дополняют переписку, голоса представлены текстом. Настоящие данные Telegram здесь не используются.'};
    else if(url.pathname==='/storage'){
      const copyBytes=this.exportCopies.reduce((total,item)=>total+item.bytes,0);
      result={disk:{used_bytes:4.8*1024**3,total_bytes:25*1024**3,free_bytes:20.2*1024**3},memory:{used_bytes:180*1024**2,total_bytes:1024**3,scope:'container'},
        totals:{archive_bytes:2863311,export_file_bytes:0,report_bytes:this.files.filter(item=>item.kind==='report').reduce((total,item)=>total+item.bytes,0),temporary_bytes:this.files.filter(item=>item.kind==='temp').reduce((total,item)=>total+item.bytes,0)},items:this.files,
        exports:{available:true,offset:0,next_offset:null,items:this.exportCopies,source_bytes:32768,copy_bytes:copyBytes,database_bytes:65536,reusable_bytes:16384-copyBytes}};
    }
    else if(url.pathname==='/files'){
      const sources=[{id:'telegram',title:'Telegram',status:'ready'},{id:'gmail',title:'Вложения Gmail',status:'ready'},{id:'drive',title:'Личный диск',status:'needs_selection'}];
      if(id){const file=this.libraryFiles.find(item=>item.id===id);if(!file)throw new ApiError('stale','Файл недоступен.');result={file:{...file,requires_confirmation:file.requires_confirmation===true||!['telegram','gmail','public'].includes(file.source)},recipients:this.dialogs.filter(item=>!item.excluded).map(item=>({id:item.id,name:item.name,username:item.username})),note:'Демонстрация: файлы вымышленные, ничего не скачивается и не отправляется.'};}
      else{const search=(url.searchParams.get('search')||'').trim(),dialog=url.searchParams.get('dialog'),source=dialog?'telegram':url.searchParams.get('source')==='gmail'?'gmail':'telegram',offset=Number(url.searchParams.get('offset')||0);const items=this.libraryFiles.filter(item=>item.source===source&&(!dialog||item.dialog===dialog)&&`${item.name} ${item.text}`.toLocaleLowerCase('ru').includes(search.toLocaleLowerCase('ru')));result={items:items.slice(offset,offset+20),source,search,offset,has_more:items.length>offset+20,sources,note:source==='gmail'?'Демо: показаны вымышленные вложения Gmail. Реального подключения в этом макете нет.':''};}
    }
    else if(url.pathname==='/context'){const scope=url.searchParams.get('scope')==='business'?'business':'personal';result={scope,text:this.savedContext[scope],max_length:scope==='business'?800:3000};}
    else throw new ApiError('unsupported','Нет такой демонстрационной страницы.');
    if(result?.dialog){result.dialog={...result.dialog,global_model:this.settings.model,effective_model:result.dialog.model==='auto'?this.settings.model:result.dialog.model,memory_recent:result.dialog.memory_recent||[],memory_status:result.dialog.memory?'ready':'empty'};}
    if(result?.capabilities)result.capabilities.voice_input=false;
    return {...clone(result),revision:result?.revision??this.revision};
  }
  async action(action,payload,revision){await delay();this.contactData();
    if(action==='ask'&&payload.conversation===true){
      if(revision!==this.assistantChat.revision)throw new ApiError('stale','Разговор изменился.');
      if(typeof payload.text!=='string'||!payload.text.trim()||payload.text.length>3500||!['auto','luna','sol'].includes(payload.model))throw new ApiError('invalid_request','Проверьте сообщение.');
      const answer='Это демонстрационный ответ, без обращения к ИИ.\n\nВ рабочем разговоре помощник учитывает предыдущие сообщения. Напишите цель, срок и то, что уже известно, — это поможет подготовить полезный ответ.';
      const total=this.assistantChat.messages.length/2;
      this.assistantChat={...this.assistantChat,revision:revision+1,messages:[...this.assistantChat.messages,{role:'user',text:payload.text.trim()},{role:'assistant',text:answer}].slice(-40),context_pairs_used:total,context_pairs_total:total};
      return {answer,conversation:clone(this.assistantChat),revision:this.assistantChat.revision};
    }
    if(action==='assistant_chat_clear'&&revision!==this.assistantChat.revision)throw new ApiError('stale','Разговор изменился.');
    if(action==='timing.configure'){
      const person=payload.id?this.dialogs.find(item=>item.id===payload.id):null;if(payload.id&&!person)throw new ApiError('stale','Собеседник недоступен.');
      const entry=person?this.timing.recipients[person.id]:null,expected=person?entry?.revision||0:this.timing.revision;
      if(revision!==expected||person&&payload.global_revision!==this.timing.revision)throw new ApiError('stale','Настройки скорости изменились.');
      const values=person?{auto_enabled:null,normal_wait_seconds:null,stealth_wait_seconds:null,normal_owner_pause_seconds:null,stealth_owner_pause_seconds:null,burst_seconds:null,...entry?.values}:{...this.timing.global};
      for(const key of ['auto_enabled','normal_wait_seconds','stealth_wait_seconds','normal_owner_pause_seconds','stealth_owner_pause_seconds','burst_seconds'])if(Object.hasOwn(payload,key)){
        const value=payload[key],valid=person&&value===null||(key==='auto_enabled'?typeof value==='boolean':Number.isInteger(value)&&value>=0&&value<=(key==='burst_seconds'?60:3600));
        if(!valid)throw new ApiError('invalid_request','Проверьте скорость ответов.');values[key]=value;
      }
      if(person)this.timing.recipients[person.id]={values,revision:expected+1};else{this.timing.global=values;this.timing.revision+=1;this.timing.configured=true;}
      return {message:'Скорость сохранена только в демонстрации.',revision:expected+1};
    }
    if((action.startsWith('personalization.')||action.startsWith('draft.')||action.startsWith('file.')&&action!=='file.open_url')&&revision!==this.revision)throw new ApiError('stale','Данные демонстрации изменились.');
    if(action==='draft.send'){
      const draft=this.replyDrafts.find(item=>item.id===payload.id);
      if(!draft||draft.state!=='ready')throw new ApiError('personalization_draft_invalid','Черновик устарел.');
      if(!draft.can_send)throw new ApiError('not_ready','Отправка пока недоступна.');
      if(Object.hasOwn(payload,'acknowledge_unverified_source')&&typeof payload.acknowledge_unverified_source!=='boolean')throw new ApiError('invalid_request','Проверьте согласие.');
      if(draft.requires_verification_ack===true&&payload.acknowledge_unverified_source!==true)throw new ApiError('draft_document_unverified','Нужно отдельное согласие после предупреждения.');
    }
    const selectedFile=action==='file.send'?this.libraryFiles.find(item=>item.id===payload.id):null;
    const fileConfirmation=action==='file.send'&&(selectedFile?.requires_confirmation===true||!['telegram','gmail','public'].includes(selectedFile?.source));
    if(DESTRUCTIVE.has(action)||fileConfirmation||action==='file.send'&&Object.hasOwn(payload,'confirmation_token')){
      if(!payload.confirmation_token){const token=requestId();this.confirmations.set(token,{action,payload:clone(payload),revision});return{confirmation:{token,message:'Подтвердите выбранное действие.'}};}
      const saved=this.confirmations.get(payload.confirmation_token);this.confirmations.delete(payload.confirmation_token);
      const clean={...payload};delete clean.confirmation_token;
      if(!saved||saved.action!==action||JSON.stringify(saved.payload)!==JSON.stringify(clean)||saved.revision!==revision)throw new ApiError('stale','Подтверждение устарело.');
    }
    if(action==='assistant_chat_clear'){
      this.assistantChat={...this.assistantChat,revision:revision+1,messages:[],context_pairs_used:0,context_pairs_total:0};
      return {conversation:clone(this.assistantChat),message:'Начат новый демонстрационный разговор.',revision:this.assistantChat.revision};
    }
    let result={message:'Готово · только в демонстрации'};const dialog=this.dialogs.find(item=>item.id===payload.id);
    if(action.startsWith('dialog.')&&!dialog)throw new ApiError('stale','Диалог не найден.');
    if(action.startsWith('contact.')){
      if(action==='contact.pick')return {message:'Демо: в рабочей версии откроется выбор аккаунта в Telegram. Никаких сообщений людям не отправляется.',expires_in:payload.id?600:null};
      if(action==='contact.name_save'){
        const person=this.contacts.find(p=>p.id===payload.id);
        if(!person||typeof payload.name!=='string'||payload.name.length>80||/[\p{Cc}\p{Cf}\p{Cs}]/u.test(payload.name))throw new ApiError('invalid_request','Проверьте имя.');
        person.private_label=person.private_label||person.name;person.confirmed_name=payload.name.trim();person.name=person.confirmed_name||person.private_label;
      }else if(action==='contact.voice_reply'){
        const person=this.contacts.find(p=>p.id===payload.id);
        if(!person?.voice_reply||person.voice_reply.revision!==payload.voice_revision)throw new ApiError('stale','Обновите карточку человека.');
        if(typeof payload.enabled!=='boolean')throw new ApiError('invalid_request','Выберите формат ответа.');
        if(person.voice_reply.enabled!==payload.enabled){person.voice_reply.enabled=payload.enabled;person.voice_reply.revision++;}
        this.revision++;return {message:'Демо: формат сохранён',revision:this.revision};
      }else if(action==='contact.category_save'){
        const name=String(payload.name||'').trim();if(!name||name.length>80)throw new ApiError('contacts_invalid','Проверьте название.');
        if(payload.style!==undefined&&!['auto','friendly','business','formal','organizer'].includes(payload.style)||payload.priority!==undefined&&(!Number.isInteger(payload.priority)||payload.priority<0||payload.priority>1000))throw new ApiError('contacts_invalid','Проверьте манеру и приоритет.');
        if(payload.id){const category=this.contactCategories.find(item=>item.id===payload.id);if(!category)throw new ApiError('stale','Категория не найдена.');Object.assign(category,{name,style:payload.style??category.style,priority:payload.priority??category.priority});}
        else this.contactCategories.push({id:'demo_category_'+this.revision,name,style:payload.style??'auto',priority:payload.priority??0});
      }else if(action==='contact.category_delete'){
        this.contactCategories=this.contactCategories.filter(category=>category.id!==payload.id);this.contacts.forEach(person=>{person.category_ids=person.category_ids.filter(id=>id!==payload.id);});
      }else if(action==='contact.category_members'){
        const add=payload.add_ids||[],remove=payload.remove_ids||[];
        if(!this.contactCategories.some(item=>item.id===payload.id)||add.length+remove.length>100||[...add,...remove].some(id=>!this.contacts.some(person=>person.id===id)))throw new ApiError('contacts_invalid','Проверьте выбор.');
        this.contacts.forEach(person=>{if(add.includes(person.id)&&!person.category_ids.includes(payload.id))person.category_ids.push(payload.id);if(remove.includes(person.id))person.category_ids=person.category_ids.filter(id=>id!==payload.id);});
      }else throw new ApiError('unsupported','Нет действия в демонстрации.');
      this.contactCategories.sort((a,b)=>b.priority-a.priority||a.id.localeCompare(b.id));
      this.replyDrafts.forEach(item=>{if(item.state==='ready')item.state='cancelled';});
      this.revision++;return {...result,revision:this.revision};
    }
    if(action==='file.open_url'){let parsed;try{parsed=new URL(payload.url);}catch{throw new ApiError('public_file_unavailable','Проверьте ссылку.');}if(revision!==0||typeof payload.url!=='string'||payload.url.length>2048||parsed.protocol!=='https:'||parsed.username||parsed.password||/[?#]/.test(payload.url)||parsed.port&&parsed.port!=='443')throw new ApiError('public_file_unavailable','Проверьте ссылку.');const file={id:'demo_public_'+this.revision,name:'Файл по ссылке — демонстрация.txt',source:'public',requires_confirmation:demoDriveSource(parsed),mime_type:'text/plain',size:123,status:'registered',text:'',can_read:true,can_send:true};this.libraryFiles.push(file);result={id:file.id,message:'Демо: создана вымышленная карточка, ссылка не открывалась.'};}
    else if(action==='file.read'){const file=this.libraryFiles.find(item=>item.id===payload.id);if(!file?.can_read)throw new ApiError('not_ready','Чтение недоступно.');file.text='Демонстрационный план: обсудить тему семинара, распределить вопросы и проверить источники.';file.preview=file.text;file.status='text_ready';result={message:'Текст прочитан только в демонстрации. ИИ не вызывался.'};}
    else if(action==='file.analyze'){const file=this.libraryFiles.find(item=>item.id===payload.id);if(!file?.can_read||!file.text||typeof payload.question!=='string'||!payload.question.trim()||payload.question.length>1000)throw new ApiError('invalid_request','Сначала прочитайте файл и задайте вопрос до 1 000 символов.');result={answer:'Демонстрационный разбор: документ предлагает обсудить тему, распределить вопросы и проверить источники. Это заранее подготовленный пример; Sol не вызывался.'};}
    else if(action==='file.send'){const file=this.libraryFiles.find(item=>item.id===payload.id),person=this.dialogs.find(item=>item.id===payload.recipient_id&&!item.excluded);if(!file?.can_send||!person||typeof payload.caption!=='string'||payload.caption.length>1000)throw new ApiError('stale','Проверьте файл и получателя.');result={delivery_state:'sent',message:'Демо: файл отправлен только в макете. Реального сообщения в Telegram нет.'};}
    else if(action==='secretary.set_enabled')this.settings.enabled=payload.enabled;
    else if(action==='settings.set_model'){
      if(payload.scope==='effort'){
        if(!['auto','low','medium','high','xhigh','max'].includes(payload.model))throw new ApiError('invalid_request','Неизвестный уровень.');
        this.settings.reply_effort=payload.model;
      }else this.settings[payload.scope==='personal'?'owner_model':'model']=payload.model;
    }
    else if(action==='context.save')this.savedContext[payload.scope]=payload.text;
    else if(action==='file.gmail_search'){result=await this.get('/files?source=gmail&search='+encodeURIComponent(payload.search||''));}
    else if(action==='context.clear')this.savedContext[payload.scope]='';
    else if(action==='dialogs.hide')this.hidden=true;
    else if(action==='dialogs.restore')this.hidden=false;
    else if(action==='dialog.set_model')dialog.model=payload.model;
    else if(action==='dialog.set_excluded')dialog.excluded=payload.excluded;
    else if(action==='dialog.context_save')dialog.context=payload.text;
    else if(action==='dialog.context_clear')dialog.context='';
    else if(action==='dialog.memory_clear'){dialog.memory='';dialog.message_count=0;dialog.memory_recent=[];}
    else if(action==='dialog.grok_start'){dialog.grok_style=payload.style;dialog.grok_expires_at=new Date(Date.now()+1200000).toISOString();}
    else if(action==='dialog.grok_stop'){dialog.grok_style='normal';dialog.grok_expires_at=null;}
    else if(action==='dialog.export')result={text:'Демонстрационная история диалога\n\n'+dialog.memory,filename:'secretary-demo-dialog.txt'};
    else if(action==='mail.refresh')result={items:this.mail.filter(item=>!payload.source||payload.source==='all'||item.source===payload.source),sources:this.connections,checked_at:new Date().toISOString(),status:'ready',message:'Демонстрационная почта обновлена. Реальные ящики не проверялись.'};
    else if(action==='mail.summarize')result={summary:payload.id==='demo_letter_1'?'Семинары: вторник, 10:00–11:30 (аудитория 204), и четверг, 14:00–15:30 (аудитория 312). К вторнику нужно подготовить краткий разбор темы и два вопроса. Отвечать на письмо не требуется.':'Отправитель предлагает обсудить детали ближайшей встречи. Проверьте время и договорённости в оригинале письма.'};
    else if(action==='calendar.prepare'){const draft={id:'demo_draft_'+this.revision,title:payload.text.slice(0,100),start:date(1,14),end:date(1,15),location:'',description:'Синтетический пример: демонстрация не распознаёт дату из текста.',status:'awaiting',availability:'free',revision:this.revision+1,duration_proposed:false};this.proposals.push(draft);result={draft};}
    else if(action==='calendar.confirm'){const item=this.proposals.find(value=>value.id===payload.id);if(!item||item.status!=='awaiting')throw new ApiError('stale','Предложение устарело.');item.status='created';this.events.push({...item});result={status:'created',message:'Демонстрационная встреча добавлена. Ваш настоящий календарь не изменён.'};}
    else if(action==='calendar.reject')this.proposals=this.proposals.filter(item=>item.id!==payload.id);
    else if(action==='ask')result={answer:'Демонстрационный ответ\n\n1. Определите главное действие на сегодня.\n2. Выделите один спокойный час на его выполнение.\n3. Оставьте время для перерыва и проверки результата.\n\nВ рабочей версии ответ подготовит выбранная модель с вашим личным контекстом.'};
    else if(action==='summary.create')result={summary:'Елена · учебный проект\nПодготовила материалы и предложила обсудить вступление. Нужно выбрать вариант до среды.\n\nДаниил · поездка\nОбсуждаем маршрут и время выезда. Решение пока не принято.\n\nЭто вымышленные данные демонстрации.'};
    else if(action==='notifications.connect')this.settings.notifications_enabled=true;
    else if(action==='notifications.test')result={message:'Демо: уведомление показано здесь. Telegram не вызывался.'};
    else if(action==='storage.delete'){
      this.files=this.files.filter(item=>item.id!==payload.id);
      this.exportCopies=this.exportCopies.map(item=>item.id===payload.id?{...item,id:null,bytes:0}:item);
    }
    else if(action==='privacy.fact_delete')this.privacy.facts=this.privacy.facts.filter(item=>item.id!==payload.id);
    else if(action==='privacy.recipient'){
      const recipient=this.privacy.recipients.find(item=>item.id===payload.id);if(!recipient)throw new ApiError('stale','Собеседник недоступен.');
      if(payload.allowed_fact_ids!==undefined){if(!Array.isArray(payload.allowed_fact_ids)||payload.allowed_fact_ids.some(id=>!this.privacy.facts.some(fact=>fact.id===id&&fact.level!=='public')))throw new ApiError('invalid_request','Проверьте факты.');for(const fact of this.privacy.facts){if(fact.level==='public')continue;fact.allowed_recipient_ids=fact.allowed_recipient_ids.filter(id=>id!==recipient.id);if(payload.allowed_fact_ids.includes(fact.id))fact.allowed_recipient_ids.push(recipient.id);}}Object.assign(recipient,{stealth:Boolean(payload.stealth),trusted_group:payload.trusted_group,custom_style:payload.custom_style});
    }
    else if(action==='privacy.fact_save'){
      const ids=Array.isArray(payload.allowed_recipient_ids)?payload.allowed_recipient_ids:[];
      if(!['public','trusted','selected'].includes(payload.level)||!payload.label?.trim()||!payload.text?.trim()||(payload.level!=='public'&&!ids.length)||ids.some(id=>!this.privacy.recipients.some(person=>person.id===id)))throw new ApiError('invalid_response','Проверьте факт и получателей.');
      const fact={id:payload.id||'demo_fact_'+this.revision,connection_id:payload.connection_id||'demo_connection',label:payload.label,text:payload.text,level:payload.level,allowed_recipient_ids:payload.level==='public'?[]:ids};
      const index=this.privacy.facts.findIndex(item=>item.id===fact.id);if(index>=0)this.privacy.facts[index]=fact;else this.privacy.facts.push(fact);
    }
    else if(action==='personalization.global'){if(payload.stealth_model!==undefined){if(!['luna','sol','auto'].includes(payload.stealth_model))throw new ApiError('invalid_request','Проверьте модель.');this.personalGlobal.stealth_model=payload.stealth_model;}for(const name of ['enabled','global_stealth','signature_enabled'])if(payload[name]!==undefined){if(typeof payload[name]!=='boolean')throw new ApiError('invalid_request','Проверьте настройку.');this.personalGlobal[name]=payload[name];}this.replyDrafts.forEach(item=>{if(item.state==='ready')item.state='cancelled';});}
    else if(action==='personalization.configure'){
      const item=this.personalPolicies[payload.id];if(!item)throw new ApiError('stale','Собеседник недоступен.');const special=['flirt','troll'].includes(payload.style);if(payload.stealth_model!==undefined){if(!['inherit','luna','sol','auto'].includes(payload.stealth_model))throw new ApiError('invalid_request','Проверьте модель.');item.policy.stealth_model_override=payload.stealth_model==='inherit'?null:payload.stealth_model;}
      if(special&&!payload.manual_activation)throw new ApiError('personalization_manual_mode_required','Нужно ручное включение.');
      Object.assign(item.policy,{...(payload.enabled!==undefined?{enabled:payload.enabled}:{}),style:payload.style,special_state:special?'manual':'off',special_expires_at:special?Date.now()/1000+1200:null,...(payload.parameters?{parameters:parametersFrom(payload.parameters)}:{}),...(payload.authority?{authority:payload.authority}:{})});
    }
    else if(action==='personalization.calibration_answer'){
      const item=this.personalPolicies[payload.id];if(!item||item.calibration.complete||!payload.text?.trim()||payload.text.length>2000)throw new ApiError('personalization_invalid','Проверьте ответ.');
      item.desired_examples.push({id:'demo_example_'+this.revision,text:payload.text,approved:false,origin:'owner',style:item.policy.style==='auto'?'friendly':item.policy.style});item.calibration.round+=1;item.calibration.can_finish=item.calibration.round>=3;item.calibration.complete=item.calibration.round>=5;item.calibration.question='Учебная ситуация: собеседник изменил план. Как бы вы спокойно уточнили детали?';
    }
    else if(action==='personalization.example_approve'){
      const item=this.personalPolicies[payload.id],example=item?.desired_examples.find(value=>value.id===payload.example_id);
      if(!example||!['owner','owner_edit'].includes(example.origin)||example.approved!==false)throw new ApiError('personalization_invalid','Пример нельзя применить.');example.approved=true;
      result={message:'Демо: манера одобрена для этого человека. Настоящий ИИ не обучался.'};
    }
    else if(['personalization.adaptation','personalization.adaptation_rollback','personalization.example_delete'].includes(action)){
      const item=this.personalPolicies[payload.id];if(!item)throw new ApiError('stale','Собеседник недоступен.');
      if(action==='personalization.adaptation'){
        if(typeof payload.enabled!=='boolean')throw new ApiError('invalid_request','Проверьте настройку.');item.adaptation.enabled=payload.enabled;
      }else if(action==='personalization.adaptation_rollback'){
        if(!Number.isInteger(payload.version)||!item.adaptation.versions.some(version=>version.version===payload.version))throw new ApiError('stale','Версия недоступна.');
        item.adaptation.version++;item.adaptation.versions.unshift({version:item.adaptation.version,reason:'synthetic_rollback'});item.adaptation.versions=item.adaptation.versions.slice(0,20);
      }else{
        if(![...item.desired_examples,...item.observed_examples].some(example=>example.id===payload.example_id))throw new ApiError('stale','Пример недоступен.');
        item.desired_examples=item.desired_examples.filter(example=>example.id!==payload.example_id);item.observed_examples=item.observed_examples.filter(example=>example.id!==payload.example_id);item.adaptation.version++;item.adaptation.versions=[];
      }
      this.replyDrafts.filter(draft=>draft.recipient_id===payload.id&&draft.state==='ready').forEach(draft=>{draft.state='cancelled';});
      result={message:'Демонстрация: изменён только вымышленный профиль; настоящий ИИ не обучался.'};
    }
    else if(action==='personalization.calibration_finish'){
      const item=this.personalPolicies[payload.id];if(!item||item.calibration.round<3)throw new ApiError('personalization_invalid','Сначала ответьте на три ситуации.');item.calibration.complete=true;
    }
    else if(action.startsWith('draft.')){
      const draft=this.replyDrafts.find(item=>item.id===payload.id);if(!draft||draft.state!=='ready')throw new ApiError('personalization_draft_invalid','Черновик устарел.');
      if(action==='draft.edit'){if(!draft.can_edit||!payload.text?.trim()||payload.text.length>3500)throw new ApiError('personalization_invalid','Проверьте текст.');draft.body=payload.text;}
      else if(action==='draft.send'){draft.state='sent';draft.owner_reviewed_unverified=draft.requires_verification_ack===true&&payload.acknowledge_unverified_source===true;result={delivery_state:'sent',message:'Демо: показано подтверждение. Никакое сообщение в Telegram не отправлялось.'};}
      else if(action==='draft.reject')draft.state='rejected';
      else if(action==='draft.feedback')result={message:'Демо: оценка сохранена. Ответ не отправлен; ИИ не обучался.',draft:{...draft,revision:this.revision+1}};
      else throw new ApiError('unsupported','Действие не поддержано.');
    }
    else throw new ApiError('unsupported','Это действие не реализовано в демонстрации.');
    this.revision+=1;if(dialog)dialog.revision=this.revision;return {...clone(result),revision:this.revision};
  }
  dispose(){this.confirmations.clear();this.savedContext={};this.mail=[];this.dialogs=[];this.libraryFiles=[];}
  async importArchive(){await delay();return {imported:0,duplicates:0,conflicts:0,skipped_chats:0,skipped_messages:0,media_without_transcript:0,message:'Демонстрация: файл не сохранялся и не отправлялся на сервер.'};}
}
