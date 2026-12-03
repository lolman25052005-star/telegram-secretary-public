/* Private data lives only in page memory. Only an enum theme preference may persist. */
export const THEME_KEY='secretary.appearance';
export function replyModelName(id,fallback){
  return ({'claude-opus-5-5':'Opus 5.5','claude-fable-5-1':'Fable 5.1','claude-sonnet-5-5':'Sonnet 5.5','claude-haiku-5-5':'Haiku 5.5'})[id]||fallback;
}
export function themePreference(value){return ['system','light','dark'].includes(value)?value:'system';}
export function readThemePreference(storage){try{return themePreference(storage?.getItem(THEME_KEY));}catch{return 'system';}}
export function saveThemePreference(storage,value){
  const preference=themePreference(value);
  try{if(preference==='system')storage?.removeItem(THEME_KEY);else storage?.setItem(THEME_KEY,preference);}catch{return false;}
  return Boolean(storage);
}
export function effectiveTheme(preference,telegramTheme,systemDark=false){return themePreference(preference)==='system'?(telegramTheme==='dark'||telegramTheme!=='light'&&systemDark?'dark':'light'):preference;}
export function canResumeRefresh({authenticated,dirty,loading,mutating,modalOpen,editing,voice,route},elapsed){
  return Boolean(authenticated&&!dirty&&!loading&&!mutating&&!modalOpen&&!editing&&!voice&&elapsed>=30000&&
    ['overview','desk','dialogs','mail','calendar','calendar/week','calendar/today','storage','status','drafts'].includes(route));
}
export function freshnessLabel({demo=false,loadedAt=0,loading=false}={}){
  if(demo)return 'Демо · вымышленные данные';
  if(loading)return 'Обновляем…';
  if(!Number.isFinite(loadedAt)||loadedAt<=0)return 'Ещё не загружено';
  return 'Получено '+new Intl.DateTimeFormat('ru-RU',{hour:'2-digit',minute:'2-digit',second:'2-digit'}).format(new Date(loadedAt));
}
export function overviewCount(data,key){
  const value=data?.counts?.[key],meta=data?.counts_meta?.[key];
  if(meta?.status==='loading')return {value:'Загрузка…',hint:'Проверяем свежие данные'};
  if(meta?.status==='error'&&!Number.isInteger(value))return {value:'Нет связи',hint:'Откройте раздел для повтора'};
  if(!Number.isInteger(value)||value<0)return {value:'Не загружено',hint:key==='dialogs'?'Откройте диалоги':key==='mail'?'Откройте почту':'Откройте календарь'};
  const scoped=meta?.scope||({dialogs:'visible',mail:'loaded',events:'loaded'}[key]);
  return {value:String(value)+(meta?.limited===true?'+':''),hint:meta?.status==='error'?'Сохранённые данные':scoped==='total'?'Всего':key==='dialogs'?'В видимом списке':key==='mail'?'Последние письма':'Сегодня · Москва'};
}
export function proposedDurationNotice(item){
  return item?.duration_proposed===true?'Длительность предложена автоматически: 30 минут. Собеседник её не подтверждал; проверьте окончание перед записью.':'';
}
export class ApiError extends Error {
  constructor(code, message, status = 0) { super(message); this.name = 'ApiError'; this.code = code; this.status = status; }
}
export const MESSAGES = Object.freeze({
  unauthorized: 'Откройте мини-приложение заново через кнопку в Telegram.',
  expired_session: 'Сессия завершена. Закройте мини-приложение и откройте его заново через кнопку в Telegram.',
  forbidden: 'Это личное пространство владельца бота. Для этого аккаунта доступ закрыт.',
  stale: 'Данные уже изменились. Обновите страницу и проверьте текущее состояние.',
  conflict: 'Данные уже изменились. Обновите страницу и повторите выбор.',
  unavailable: 'Сервис временно недоступен. Попробуйте обновить данные чуть позже.',
  not_ready: 'Подключение пока не готово. Проверьте его в настройках.',
  rate_limited: 'Слишком много запросов. Подождите немного перед следующим действием.',
  busy: 'Предыдущий запрос ещё выполняется. Проверьте сохранённый разговор чуть позже.',
  unknown: 'Не удалось подтвердить результат. Обновите данные перед новой попыткой.',
  timeout: 'Ответ занял больше времени. Обновите данные, чтобы проверить результат.',
  network: 'Нет соединения с секретарём. Проверьте интернет и обновите данные.',
  unsupported: 'Эта функция ещё не подключена к мини-приложению. Она доступна в меню бота.',
  summary_sensitive: 'В письме распознаны данные для входа. Его текст не передаётся ИИ; прочитайте оригинал.',
  summary_limit: 'Достигнут лимит: не более 20 сводок писем в сутки. Новые сводки станут доступны позже.',
  summary_unknown: 'Результат прошлой сводки не подтверждён. Автоматического повтора и нового запроса к ИИ нет.',
  source_not_configured: 'Для этого ящика пока не найдена нужная папка Gmail. Проверьте настройку пересылки.',
  summary_unavailable: 'Создание сводки пока недоступно. Текст письма можно прочитать в этой карточке.',
  mail_missing: 'Письмо больше недоступно в подключённом ящике. Обновите список почты.',
  event_missing: 'Событие больше недоступно в подключённом календаре. Обновите список событий.',
  journal_missing: 'Запись больше недоступна в истории. Обновите раздел.',
  voice_invalid: 'Формат или звук не удалось проверить. Запишите сообщение заново: до 60 секунд.',
  voice_size_limit: 'Запись превышает 5 МБ. Запишите более короткое сообщение.',
  voice_limit: 'Достигнут дневной предел голосового ввода: 180 секунд или 12 попыток. Сейчас можно ввести текст вручную.',
  voice_failed: 'Не удалось подтвердить расшифровку. Запрос автоматически не повторяется; можно ввести текст вручную.',
  voice_transcript_limit: 'Расшифровка пуста или длиннее 4 096 символов. Попробуйте более короткую запись.',
  speech_disabled: 'Озвучка пока выключена. Текст ответа остаётся доступен.',
  speech_limit: 'Достигнут лимит расходов на озвучку. Текст ответа остаётся доступен.',
  speech_text_limit: 'Этот ответ слишком длинный для озвучки. Попросите помощника ответить короче.',
  speech_uncertain: 'Результат озвучки не подтверждён. Новый платный запрос автоматически не выполняется.',
  speech_failed: 'Не удалось получить озвучку. Текст ответа сохранён; автоматического повтора нет.',
  archive_invalid:'Не удалось проверить архив. Нужен экспорт Telegram Desktop в формате JSON с личными диалогами выбранных людей.',
  archive_size_limit:'Архив превышает 16 МБ. Экспортируйте меньше диалогов или меньший период без медиафайлов.',
  storage_refused:'Этот файл нельзя удалить. Обновите список: данные могли измениться.',
  file_unavailable:'Оригинал файла недоступен или превышает поддерживаемый размер. Обновите список и проверьте источник.',
  file_too_large:'Файл превышает доступный размер для этого источника. Его сведения можно посмотреть, но чтение и отправка пока недоступны.',
  public_file_unavailable:'Не удалось безопасно получить файл. Нужна прямая HTTPS-ссылка без параметров и входа в аккаунт; размер — до 8 МБ.',
  invalid_request:'Проверьте заполнение формы и выбранных получателей.',
  choose_recipient:'Выберите конкретных собеседников для этого факта.',
  contacts_invalid:'Проверьте название категории и выбранных людей. За один раз можно изменить до 100 контактов.',
  contacts_limit:'Достигнут предел списка контактов или категорий. Уменьшите выбор и повторите действие.',
  contact_merge_conflict:'Карточки не объединены: подтверждённые имена для обращения отличаются. Проверьте имя в обеих карточках, затем снова выберите точного человека в Telegram.',
  workspace_dialog_limit:'Список диалогов слишком велик для одной страницы. Нужна дополнительная настройка просмотра.',
  personalization_invalid:'Проверьте параметры и выбранного собеседника.',
  personalization_stale:'Настройки или разговор изменились. Обновите раздел перед продолжением.',
  personalization_manual_mode_required:'Этот режим включается вручную только для одного человека.',
  personalization_draft_invalid:'Черновик изменился или больше недоступен. Обновите список.',
  draft_expired:'Срок согласования истёк. Обновите очередь: старый ответ больше не отправляется.',
  draft_confirmation_expired:'Подтверждение устарело. Откройте ответ заново и проверьте текст перед отправкой.',
  draft_context_changed:'В диалоге появились изменения. Обновите очередь и проверьте новый ответ.',
  draft_revoked:'Доступ или правила этого диалога изменились. Отправка заблокирована.',
  draft_rejected:'Этот ответ отклонён. Обновите очередь; повторная отправка заблокирована.',
  draft_paused:'Секретарь на общей паузе. Ответ не отправлен. Управление паузой — в разделе «Дела».',
  draft_connection_unavailable:'Не удалось проверить подключение Telegram. Обновите состояние перед новой попыткой.',
  draft_failed:'Telegram отклонил отправку. Ответ не отправлен; проверьте подключение и подготовьте новый черновик.',
  academic_invalid_settings:'Проверьте источник, назначение, разрешённые виды сведений и авторов.',
  academic_disable_first:'Сначала выключите сбор этого источника и сохраните настройку.',
  academic_unavailable:'Учебные источники сейчас недоступны. Сохранённые права не изменены.',
  export_unavailable:'Не удалось подтвердить состояние выгрузки. Обновите данные и проверьте очередь перед новым запросом.',
  claude_budget:'Месячного остатка Claude с учётом удержаний недостаточно для следующего запроса. Платный запрос остановлен; проверьте бюджет и резерв в разделе расходов.',
  claude_accounting:'Учёт расходов Claude требует проверки. Платный запрос остановлен; обновите раздел расходов. Неопределённые списания остаются зарезервированными.',
  draft_uncertain:'Доставка не подтверждена. Проверьте диалог и обновите статус. Повторная отправка заблокирована.',
  draft_already_sent:'Этот ответ уже отправлен. Обновите очередь.',
  draft_document_unverified:'Источник не проверен. Откройте ответ и ознакомьтесь с предупреждением перед отдельным подтверждением.',
  personalization_owner_confirmation_required:'Для этого действия нужно ваше подтверждение.',
  personalization_calibration_limit:'Все ситуации уже пройдены. Проверьте собранные примеры.',
  busy: 'Предыдущее действие ещё завершается. Подождите немного и обновите раздел.',
  already_attempted: 'Этот запрос уже был принят. Обновите раздел и проверьте результат перед новой попыткой.',
});
export function requestId() {
  if (!globalThis.crypto?.getRandomValues) throw new ApiError('unavailable', MESSAGES.unavailable);
  const data = new Uint8Array(16); globalThis.crypto.getRandomValues(data);
  return Array.from(data, item => item.toString(16).padStart(2, '0')).join('');
}
export function safeMessage(error) {
  return MESSAGES[error?.code] || (error instanceof ApiError && error.message.length < 300 ? error.message : MESSAGES.unavailable);
}
export function isDemoLocation(location) {
  return ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname) && new URLSearchParams(location.search).get('demo') === '1';
}
export function normalizedRoute(route) {
  if(typeof route==='string'&&/^files\/dialog\/[A-Za-z0-9_-]{1,256}$/.test(route))return route;
  if(route==='files/dialog'||typeof route!=='string'||!/^(overview|desk|search|dialogs|mail|calendar|settings|ask|context|summaries|notifications|status|help|storage|privacy|contacts|archives|personalization|drafts|timing|files|academic|exports)(\/[a-zA-Z0-9_%.-]{1,256})?$/.test(route))return 'overview';
  try{decodeURIComponent(route);}catch{return 'overview';}
  return route;
}
export function createHomeScreenController(telegram, onChange = ()=>{}, {timeout=5000}={}) {
  let disposed=false,timer=null,request=0,status='checking';
  const supported=Boolean(telegram?.isVersionAtLeast?.('8.0')&&typeof telegram.checkHomeScreenStatus==='function'&&typeof telegram.addToHomeScreen==='function');
  const publish=value=>{if(disposed)return;status=value;onChange(value);};
  const added=()=>{clearTimeout(timer);request+=1;publish('added');};
  if(supported)telegram.onEvent?.('homeScreenAdded',added);
  return {
    get status(){return status;},
    check(){
      if(disposed)return;
      clearTimeout(timer);const current=++request;
      if(!supported){publish('unsupported');return;}
      publish('checking');
      timer=setTimeout(()=>{if(current===request)publish('unavailable');},timeout);
      try{telegram.checkHomeScreenStatus(value=>{
        if(disposed||current!==request)return;
        clearTimeout(timer);publish(['unsupported','unknown','added','missed'].includes(value)?value:'unavailable');
      });}catch{clearTimeout(timer);publish('unavailable');}
    },
    add(){
      if(disposed||!supported||!['missed','unknown'].includes(status))return false;
      try{telegram.addToHomeScreen();if(status!=='added')publish('requested');return true;}catch{publish('unavailable');return false;}
    },
    dispose(){disposed=true;request+=1;clearTimeout(timer);if(supported)telegram.offEvent?.('homeScreenAdded',added);}
  };
}
export function homeScreenCopy(status) {
  return ({
    checking:{label:'Проверяем устройство…',text:'Проверяем поддержку ярлыка в Telegram.',canAdd:false},
    unsupported:{label:'Ярлык недоступен здесь',text:'Этот Telegram не поддерживает ярлыки. Откройте секретаря на телефоне или используйте кнопку приложения в профиле бота.',canAdd:false},
    unknown:{label:'Добавить на экран',text:'Telegram поддерживает ярлык, но не может проверить, установлен ли он уже.',canAdd:true},
    missed:{label:'Добавить на экран',text:'Открывайте секретаря по отдельной иконке на телефоне, без поиска чата.',canAdd:true},
    added:{label:'Ярлык уже добавлен',text:'Секретарь доступен по иконке на главном экране устройства.',canAdd:false},
    requested:{label:'Проверить ярлык',text:'Подтвердите добавление в окне Telegram. Установка пока не подтверждена; проверьте главный экран.',canAdd:false},
    unavailable:{label:'Проверить ещё раз',text:'Не удалось получить ответ Telegram. Можно проверить поддержку повторно.',canAdd:false}
  })[status]||{label:'Проверить ещё раз',text:'Статус ярлыка пока неизвестен.',canAdd:false};
}
export function assertRelativePath(path) {
  if (typeof path !== 'string' || !/^\/[a-z0-9/_?=&%.,:+-]*$/i.test(path) || path.startsWith('//') || path.includes('..')) {
    throw new ApiError('invalid_path', 'Некорректный адрес запроса.');
  }
  return path;
}
export class Client {
  constructor() { this.csrf = ''; this.inFlight = new Set(); }
  async request(path, {method = 'GET', body, signal, timeout = 45000} = {}) {
    assertRelativePath(path);
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (signal?.aborted) controller.abort(); else signal?.addEventListener('abort', abort, {once: true});
    const timer = setTimeout(abort, timeout);
    this.inFlight.add(controller);
    try {
      const headers = {'Accept': 'application/json'};
      const multipart = typeof FormData !== 'undefined' && body instanceof FormData;
      if (body !== undefined && !multipart) headers['Content-Type'] = 'application/json';
      if (this.csrf) headers['X-CSRF-Token'] = this.csrf;
      const result = await fetch('/api/v1' + path, {method, headers, body: body === undefined ? undefined : multipart ? body : JSON.stringify(body),
        credentials: 'same-origin', cache: 'no-store', redirect: 'error', referrerPolicy: 'no-referrer', signal: controller.signal});
      if (Number(result.headers.get('Content-Length')) > 524288) throw new ApiError('invalid_response', MESSAGES.unavailable);
      const raw = await boundedResponseText(result);
      let payload; try { payload = JSON.parse(raw); } catch { throw new ApiError('invalid_response', MESSAGES.unavailable); }
      if (!result.ok || payload.ok === false) {
        const code = payload.error?.code || payload.code || ({401:'unauthorized',403:'forbidden',409:'stale',429:'rate_limited'}[result.status]) || 'unavailable';
        throw new ApiError(code, MESSAGES[code] || 'Не удалось выполнить действие. Обновите данные и проверьте результат.', result.status);
      }
      const data = payload.data ?? payload;
      if (data && typeof data === 'object' && !Array.isArray(data) && data.revision === undefined && Number.isInteger(payload.revision)) data.revision = payload.revision;
      return data;
    } catch (error) {
      if (error instanceof ApiError) throw error;
      if (signal?.aborted) throw new DOMException('Aborted', 'AbortError');
      throw new ApiError(controller.signal.aborted ? 'timeout' : 'network', controller.signal.aborted ? MESSAGES.timeout : MESSAGES.network);
    } finally { clearTimeout(timer); signal?.removeEventListener('abort', abort); this.inFlight.delete(controller); }
  }
  async authenticate(initData) {
    if (typeof initData !== 'string' || !initData || initData.length > 16384) throw new ApiError('unauthorized', MESSAGES.unauthorized);
    const result = await this.request('/session', {method: 'POST', body: {init_data: initData}, timeout: 15000});
    if (typeof result.csrf_token !== 'string' || result.csrf_token.length < 16) throw new ApiError('invalid_response', MESSAGES.unavailable);
    this.csrf = result.csrf_token;
  }
  get(path, signal) { return this.request(path, {signal}); }
  async synthesize(answerId, signal) {
    if(typeof answerId!=='string'||!(/^[1-9][0-9]{0,15}$/).test(answerId)||!Number.isSafeInteger(Number(answerId)))throw new ApiError('invalid_request',MESSAGES.invalid_request);
    const controller=new AbortController(),abort=()=>controller.abort();
    if(signal?.aborted)controller.abort();else signal?.addEventListener('abort',abort,{once:true});
    const timer=setTimeout(abort,60000);this.inFlight.add(controller);
    try{
      const response=await fetch('/api/v1/speech',{method:'POST',headers:{'Accept':'audio/wav','Content-Type':'application/json','X-CSRF-Token':this.csrf},
        body:JSON.stringify({answer_id:answerId}),credentials:'same-origin',cache:'no-store',redirect:'error',referrerPolicy:'no-referrer',signal:controller.signal});
      if(!response.ok){
        let value;try{value=JSON.parse(await boundedResponseText(response));}catch{throw new ApiError('speech_failed',MESSAGES.speech_failed,response.status);}
        const code=value?.error?.code||'speech_failed';throw new ApiError(code,MESSAGES[code]||MESSAGES.speech_failed,response.status);
      }
      const maximum=5760044;
      if(response.headers.get('Content-Type')?.split(';')[0]!=='audio/wav'||response.headers.get('X-Synthetic-Audio')!=='true'||Number(response.headers.get('Content-Length'))>maximum)throw new ApiError('invalid_response',MESSAGES.speech_failed);
      const reader=response.body?.getReader();if(!reader)throw new ApiError('invalid_response',MESSAGES.speech_failed);
      const chunks=[];let size=0;
      try{for(;;){const {done,value}=await reader.read();if(done)break;size+=value.byteLength;if(size>maximum)throw new ApiError('invalid_response',MESSAGES.speech_failed);chunks.push(value);}}
      finally{await reader.cancel().catch(()=>{});reader.releaseLock();}
      const result=new Blob(chunks,{type:'audio/wav'});
      if(size<46)throw new ApiError('invalid_response',MESSAGES.speech_failed);
      const header=new Uint8Array(await result.slice(0,12).arrayBuffer());
      if(String.fromCharCode(...header.slice(0,4))!=='RIFF'||String.fromCharCode(...header.slice(8,12))!=='WAVE')throw new ApiError('invalid_response',MESSAGES.speech_failed);
      if(controller.signal.aborted)throw new DOMException('Aborted','AbortError');
      return result;
    }catch(error){
      if(error instanceof ApiError)throw error;
      if(signal?.aborted)throw new DOMException('Aborted','AbortError');
      throw new ApiError('speech_uncertain',MESSAGES.speech_uncertain);
    }finally{controller.abort();clearTimeout(timer);signal?.removeEventListener('abort',abort);this.inFlight.delete(controller);}
  }
  action(action, payload = {}, revision) {
    return this.request('/actions', {method:'POST', body:{action, payload, ...(revision === undefined ? {} : {revision}), idempotency_key:requestId()}, timeout:95000});
  }
  async transcribe(blob, purpose, signal) {
    const type=String(blob?.type||'').split(';',1)[0].trim().toLowerCase();
    const allowed=['audio/webm','audio/ogg','audio/mp4','audio/wav','audio/x-wav'].includes(type);
    if (!(blob instanceof Blob) || !blob.size || blob.size>5*1024*1024 || !allowed || !['ask','calendar_draft'].includes(purpose)) throw new ApiError('voice_invalid','Запись не подходит: используйте до 60 секунд и 5 МБ.');
    const extension=type.startsWith('audio/webm')?'webm':type.startsWith('audio/ogg')?'ogg':type==='audio/mp4'?'m4a':'wav';
    const body=new FormData();body.append('audio',blob,'recording.'+extension);body.append('purpose',purpose);body.append('idempotency_key',requestId());
    const data=await this.request('/voice/transcribe',{method:'POST',body,signal,timeout:95000});
    if(typeof data.text!=='string'||!data.text.trim()||data.text.length>4096)throw new ApiError('invalid_response',MESSAGES.unavailable);
    return data.text;
  }
  async importArchive(file, recipients, signal){
    if(!(file instanceof Blob)||!file.size||file.size>16*1024*1024)throw new ApiError('archive_size_limit',MESSAGES.archive_size_limit);
    if(!Array.isArray(recipients)||!recipients.length||recipients.length>200||recipients.some(id=>typeof id!=='string'||!/^[a-zA-Z0-9_-]{1,256}$/.test(id)))throw new ApiError('archive_invalid',MESSAGES.archive_invalid);
    const body=new FormData();body.append('file',file,'export.json');body.append('recipients',JSON.stringify([...new Set(recipients)]));body.append('idempotency_key',requestId());
    return this.request('/archive/import',{method:'POST',body,signal,timeout:95000});
  }
  dispose() { for (const item of this.inFlight) item.abort(); this.inFlight.clear(); this.csrf = ''; }
}

export async function boundedResponseText(result){
  const limit=524288;
  if(!result.body?.getReader){
    const raw=await result.text();
    if(new TextEncoder().encode(raw).byteLength>limit)throw new ApiError('invalid_response',MESSAGES.unavailable);
    return raw;
  }
  const reader=result.body.getReader(),decoder=new TextDecoder('utf-8',{fatal:true});
  let count=0,raw='';
  try{
    while(true){
      const {done,value}=await reader.read();if(done)break;
      count+=value.byteLength;
      if(count>limit){await reader.cancel();throw new ApiError('invalid_response',MESSAGES.unavailable);}
      raw+=decoder.decode(value,{stream:true});
    }
    return raw+decoder.decode();
  }finally{reader.releaseLock();}
}
export function initials(name) {
  return String(name || 'С').trim().split(/\s+/u).slice(0,2).map(word => Array.from(word)[0] || '').join('').toLocaleUpperCase('ru');
}
export function formatDate(value, {time = true} = {}) {
  const date = new Date(value);
  if (!value || Number.isNaN(date.getTime())) return 'Дата не указана';
  return new Intl.DateTimeFormat('ru-RU', {timeZone:'Europe/Moscow',day:'numeric',month:'short',...(time ? {hour:'2-digit',minute:'2-digit'} : {})}).format(date);
}
export function timeLeft(expiresAt, now = Date.now()) {
  const end = typeof expiresAt === 'number' ? expiresAt * 1000 : new Date(expiresAt).getTime();
  const remaining = Math.max(0, Math.ceil((end - now) / 1000));
  if (!Number.isFinite(remaining) || remaining <= 0) return 'Завершён';
  return `${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2,'0')}`;
}
export function downloadText(text, name = 'secretary.txt') {
  if (typeof text !== 'string' || text.length > 524288) throw new ApiError('invalid_response', MESSAGES.unavailable);
  const cleanName = /^[a-zA-Z0-9_-]{1,60}\.txt$/.test(name) ? name : 'secretary.txt';
  const objectUrl = URL.createObjectURL(new Blob(['\uFEFF', text], {type:'text/plain;charset=utf-8'}));
  const link = document.createElement('a'); link.href = objectUrl; link.download = cleanName;
  document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}
