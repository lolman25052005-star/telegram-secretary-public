/* Timing controls only; all effective state and permissions come from the server. */
import {opaqueId} from './personalization.mjs';
const WAIT_FIELDS=['normal_wait_seconds','stealth_wait_seconds'];
const PAUSE_FIELDS=['normal_owner_pause_seconds','stealth_owner_pause_seconds'];
const INTEGER_FIELDS=[...WAIT_FIELDS,...PAUSE_FIELDS];
const pauseDuration=value=>value===0?'Без паузы':waitDuration(value);

export function waitDuration(value){
  if(!Number.isFinite(value)||value<0)return 'Не получено';
  if(value===0)return 'Сразу';
  return value<60?`${String(value).replace('.',',')} сек`:value%60===0?`${value/60} мин`:`${Math.floor(value/60)} мин ${value%60} сек`;
}
export function timingReady(data={}){
  const limits=data.limits||{},effective=data.effective||{};
  const valuesValid=values=>typeof values?.auto_enabled==='boolean'&&INTEGER_FIELDS.every(key=>Number.isInteger(values[key])&&values[key]>=0&&values[key]<=limits.wait_max)&&Number.isFinite(values.burst_seconds)&&values.burst_seconds>=0&&values.burst_seconds<=limits.burst_max;
  return data.available===true&&data.ready===true&&Number.isInteger(data.revision)&&data.revision>=0&&
    (!data.id||opaqueId(data.id)&&Number.isInteger(data.global_revision)&&data.global_revision>=0)&&
    limits.wait_min===0&&Number.isInteger(limits.wait_max)&&limits.wait_max>0&&limits.wait_max<=86400&&limits.wait_step===1&&
    limits.burst_min===0&&limits.burst_max===60&&limits.burst_step===1&&valuesValid(effective)&&valuesValid(data.global);
}
export function timingPayload(data,draft){
  if(!timingReady(data))throw Error('timing_unavailable');
  const base=data.id?{id:data.id,global_revision:data.global_revision}:{};
  if(data.id&&draft.inherit===true)return {...base,auto_enabled:null,...Object.fromEntries(INTEGER_FIELDS.map(key=>[key,null])),burst_seconds:null};
  const originalBurst=data.overrides?.burst_seconds??data.effective.burst_seconds;
  if(typeof draft.auto_enabled!=='boolean'||!INTEGER_FIELDS.every(key=>Number.isInteger(draft[key])&&draft[key]>=0&&draft[key]<=data.limits.wait_max)||!Number.isFinite(draft.burst_seconds)||draft.burst_seconds<0||draft.burst_seconds>data.limits.burst_max||!Number.isInteger(draft.burst_seconds)&&draft.burst_seconds!==originalBurst)throw Error('timing_invalid');
  return {...base,auto_enabled:draft.auto_enabled,...Object.fromEntries(INTEGER_FIELDS.map(key=>[key,draft[key]])),...(Number.isInteger(draft.burst_seconds)?{burst_seconds:draft.burst_seconds}:{})};
}

export function createTimingView(ui){
  const {el,card,intro,notice,button,linkButton,field,actionButton,replace,root,state}=ui;
  return function renderTiming(data={}){
    if(!timingReady(data)){replace(root,intro('Паузы автоответов',''),card('Состояние не получено','◷',notice('Настройки пока недоступны. Обновите экран; текущие правила не изменены.')),linkButton('К настройкам','settings','quiet'));return;}
    const person=Boolean(data.id),keys=WAIT_FIELDS,pauseKey=()=>PAUSE_FIELDS[keys.indexOf(selected)];
    const draft={...data.effective,...(person?Object.fromEntries(Object.entries(data.overrides||{}).filter(([,value])=>value!==null)):{}),inherit:person&&['auto_enabled','burst_seconds',...INTEGER_FIELDS].every(key=>data.overrides?.[key]==null)};
    // Only the server's effective reply mode is editable. Legacy timing values
    // stay in the payload for compatibility, with no second mode in the UI.
    const selected=data.effective.mode==='normal'?keys[0]:keys[1];
    const value=el('output',{class:'timing-value','aria-live':'polite'}),burstValue=el('output',{class:'timing-value','aria-live':'polite'}),pauseValue=el('output',{class:'timing-value','aria-live':'polite'}),hint=el('p',{class:'field-hint'}),summary=el('p',{class:'small-muted'});
    const slider=el('input',{type:'range',min:0,max:data.limits.wait_max,step:1,value:draft[selected],'aria-label':'Ожидание владельца'});
    const burst=el('input',{type:'range',min:0,max:60,step:1,value:draft.burst_seconds,'aria-label':'Пауза сбора серии сообщений'});
    const exactWait=el('input',{type:'number',inputmode:'numeric',min:0,max:data.limits.wait_max,step:1,value:draft[selected],'aria-label':'Точное ожидание владельца в секундах'});
    const exactBurst=el('input',{type:'number',inputmode:'numeric',min:0,max:60,step:1,value:draft.burst_seconds,'aria-label':'Точная пауза серии в секундах'});
    const pause=el('input',{type:'range',min:0,max:data.limits.wait_max,step:1,value:draft[pauseKey()],'aria-label':'Пауза после моего сообщения'});
    const exactPause=el('input',{type:'number',inputmode:'numeric',min:0,max:data.limits.wait_max,step:1,value:draft[pauseKey()],'aria-label':'Точная пауза после моего сообщения в секундах'});
    const check=(label,checked)=>{const input=el('input',{type:'checkbox',checked});return {input,node:el('label',{class:'recipient-choice'},input,el('span',{},label))};};
    const enabled=check('Разрешить автоматические ответы',draft.auto_enabled),inherit=check('Использовать общие настройки',draft.inherit);
    const refresh=(preserveExact=false)=>{
      const inherited=person&&draft.inherit,current=inherited?data.global:draft,seconds=current[selected];
      slider.value=String(seconds??0);slider.disabled=inherited;slider.setAttribute('aria-valuetext',waitDuration(seconds));value.textContent=waitDuration(seconds);
      burst.value=String(current.burst_seconds);burst.disabled=inherited;burstValue.textContent=waitDuration(current.burst_seconds);burst.setAttribute('aria-valuetext',waitDuration(current.burst_seconds));
      pause.value=String(current[pauseKey()]);pause.disabled=inherited;pauseValue.textContent=pauseDuration(current[pauseKey()]);pause.setAttribute('aria-valuetext',pauseDuration(current[pauseKey()]));
      if(!preserveExact){exactWait.value=String(seconds??0);exactBurst.value=String(current.burst_seconds);exactPause.value=String(current[pauseKey()]);}exactWait.disabled=inherited;exactBurst.disabled=inherited;exactPause.disabled=inherited;
      enabled.input.disabled=inherited;enabled.input.checked=inherited?data.global?.auto_enabled===true:draft.auto_enabled;
      hint.textContent=(inherited?'Используются общие значения. ':'')+(enabled.input.checked?'Ваша новая реплика отменяет ожидающий автоответ.':'Автоответы выключены в этих настройках. Время сохранится для следующего включения.');
      summary.textContent=`Ждать моего ответа: ${waitDuration(current[selected])} · После моей реплики: ${pauseDuration(current[pauseKey()])} · Собрать сообщения: ${waitDuration(current.burst_seconds)}`;
    };
    slider.addEventListener('input',()=>{draft[selected]=Number(slider.value);state.dirty=true;refresh();});
    burst.addEventListener('input',()=>{draft.burst_seconds=Number(burst.value);state.dirty=true;refresh();});
    pause.addEventListener('input',()=>{draft[pauseKey()]=Number(pause.value);state.dirty=true;refresh();});
    const syncExact=(input,key,max)=>{const value=Number(input.value),name=typeof key==='function'?key():key,originalBurst=data.overrides?.burst_seconds??data.effective.burst_seconds;if(input.value.trim()!==''&&(Number.isInteger(value)||name==='burst_seconds'&&value===originalBurst)&&value>=0&&value<=max){draft[name]=value;return true;}return false;};
    const exact=(input,key,max)=>{input.addEventListener('input',()=>{state.dirty=true;if(syncExact(input,key,max))refresh(true);});input.addEventListener('change',()=>{if(syncExact(input,key,max))state.dirty=true;refresh();});};
    exact(exactWait,()=>selected,data.limits.wait_max);exact(exactBurst,'burst_seconds',60);exact(exactPause,pauseKey,data.limits.wait_max);
    enabled.input.addEventListener('change',()=>{draft.auto_enabled=enabled.input.checked;state.dirty=true;refresh();});
    inherit.input.addEventListener('change',()=>{draft.inherit=inherit.input.checked;state.dirty=true;refresh();});
    const save=actionButton('Сохранить паузы','timing.configure',()=>{if(!(person&&draft.inherit)&&(!syncExact(exactWait,()=>selected,data.limits.wait_max)||!syncExact(exactBurst,'burst_seconds',60)||!syncExact(exactPause,pauseKey,data.limits.wait_max)))throw Error('timing_invalid');return timingPayload(data,draft);},data.revision,{},'');
    replace(root,intro('Паузы автоответов',person?`Настройки для ${data.name||'этого человека'}.`:'Общие правила для разрешённых диалогов.','ВЫ УПРАВЛЯЕТЕ ТЕМПОМ'),
      card('Автоматические ответы','◷',[
        data.configured!==true&&notice('Эти параметры ещё не применены. Ниже предложенные значения; прежние таймеры действуют до сохранения.','warn'),person&&inherit.node,person&&el('p',{class:'field-hint'},'Выключите наследование, чтобы задать этому человеку собственные паузы.'),enabled.node,person&&data.global.auto_enabled===false&&notice('Автоответы выключены в общих настройках скорости. Личное разрешение не обходит общий запрет.','warn'),person&&data.global.auto_enabled===false&&linkButton('Открыть общую скорость','timing','quiet'),data.blocked_by_emergency_pause===true&&notice('Секретарь сейчас на общей паузе. Сохранение скорости не снимает эту паузу.','warn'),hint]),
      card('1. Если я ещё не ответил','◷',[el('div',{class:'timing-reading'},el('span',{},'Дать мне время ответить'),value),field('Сколько ждать моего ответа',slider,'От первого входящего без вашего ответа, полученного вне паузы после вашей реплики. Следующие сообщения не обнуляют это ожидание. «Сразу» — 0 секунд.'),field('Точное ожидание, секунды',exactWait)]),
      card('2. После моего сообщения','◷',[el('div',{class:'timing-reading'},el('span',{},'Не вмешиваться, когда я отвечаю сам'),pauseValue),field('Пауза после моей реплики',pause,'От вашего последнего ручного сообщения в этом диалоге. Пока идёт пауза, бот не сохраняет и не обрабатывает новые входящие. Он не отвечает на них и не ставит их в очередь. Ноль сразу снимает эту паузу, но не возвращает пропущенные сообщения в очередь.'),field('Точная пауза, секунды',exactPause),notice('Ваш ручной ответ всегда отменяет уже готовящийся ответ ИИ, даже при нуле. На сообщения, пришедшие во время паузы, отложенного ответа не будет. Работа возобновится с первого нового сообщения после её окончания.')]),
      card('3. Собрать серию сообщений','◷',[el('div',{class:'timing-reading'},el('span',{},'Дождаться конца входящей серии'),burstValue),field('Пауза после последнего входящего',burst,'Каждое новое входящее запускает этот короткий отсчёт заново.'),field('Точная пауза серии, секунды',exactBurst),!Number.isInteger(draft.burst_seconds)&&notice('Сохранена точная пауза '+waitDuration(draft.burst_seconds)+'. Ползунок выбирает целые секунды; если его не двигать, прежнее значение сохранится.')]),
      summary,notice('После окончания паузы бот ждёт новое сообщение. С него запускается ожидание вашего ответа и сбор серии: они идут одновременно и не складываются. Например, ожидание 0 и сбор серии 6 сек означают минимум 6 сек после последнего входящего. Все нули убирают искусственные паузы; работа модели и сети всё равно занимает время. Готовый ответ отправляется без отдельной задержки.'),
      el('div',{class:'form-actions'},linkButton('Назад',person?'dialogs/'+encodeURIComponent(data.id):'settings','secondary'),save),
      notice('Паузы не меняют права бота, ручное подтверждение черновиков и 20-минутный срок флирта или стёба.'));
    refresh();
  };
}
