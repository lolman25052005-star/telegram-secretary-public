/* Owner-only controls. Export contents and Telegram identities never enter this UI. */
const idOK=value=>typeof value==='string'&&/^[A-Za-z0-9_-]{1,256}$/.test(value);
const named=value=>value&&idOK(value.id)&&typeof value.name==='string'&&value.name.length>0&&value.name.length<=80;
const distinct=items=>new Set(items.map(item=>item.id)).size===items.length;
const STATUSES=['queued','collecting','ready','sent','blocked','cancelled','uncertain'];
export function exportsReady(data){
  return data?.available===true&&Number.isSafeInteger(data.revision)&&data.revision>=0&&
    Array.isArray(data.catalog)&&data.catalog.length<=200&&data.catalog.every(item=>named(item)&&['user','group','channel'].includes(item.kind))&&distinct(data.catalog)&&
    Array.isArray(data.chats)&&data.chats.length<=30&&data.chats.every(item=>named(item)&&typeof item.enabled==='boolean'&&typeof item.scheduled==='boolean')&&distinct(data.chats)&&
    Array.isArray(data.jobs)&&data.jobs.length<=100&&data.jobs.every(item=>named(item)&&STATUSES.includes(item.status)&&
      typeof item.error==='string'&&item.error.length<=80&&Number.isInteger(item.part_count)&&item.part_count>=0&&item.part_count<=80&&
      Number.isInteger(item.sent_parts)&&item.sent_parts>=0&&item.sent_parts<=item.part_count&&Number.isFinite(item.cutoff)&&item.cutoff>0&&item.cutoff<8640000000000)&&distinct(data.jobs);
}
export function exportStatus(job){
  const states={queued:['В очереди','Ожидает начала сбора.'],collecting:['Собирается','История загружается частями. Это может занять время.'],
    ready:['Готовится к доставке','Текст собран. Доставка всех частей ещё не подтверждена.'],sent:['Доставлено','Отправка всех частей в ваш Telegram подтверждена.'],
    blocked:['Сбор остановлен','Не удалось завершить сбор. Автоматического повтора нет.'],cancelled:['Остановлено настройкой','Выбор чата изменился; незавершённая выгрузка отменена.'],
    uncertain:['Доставка не подтверждена','Автоматического повтора нет. Проверьте Telegram, затем запросите новую выгрузку при необходимости.']};
  const [label,description]=states[job.status]||['Статус неизвестен','Обновите состояние выгрузок.'];
  const reasons={network:'Нет связи с Telegram.',access_denied:'Нет доступа к истории чата.',storage_limit:'Достигнут предел хранилища выгрузок.',invalid_history:'Не удалось проверить историю.',flood_wait:'Telegram временно ограничил сбор.'};
  return {label,description:description+(job.status==='blocked'&&reasons[job.error]?' '+reasons[job.error]:''),tone:['blocked','uncertain'].includes(job.status)?'warn':''};
}
const kindName=value=>({user:'личный чат',group:'группа',channel:'канал'})[value];
const cutoffLabel=value=>new Intl.DateTimeFormat('ru-RU',{timeZone:'Europe/Moscow',day:'numeric',month:'long',hour:'2-digit',minute:'2-digit'}).format(new Date(value*1000))+' МСК';

export function createExportViews(ui){
  const {el,card,intro,notice,button,linkButton,field,replace,root,saveExport,reloadExports,notify,reportExportError,isCurrent,markDirty}=ui;
  function renderExports(data){
    const heading=intro('Выгрузки чатов','Полный доступный текст выбранных чатов — файлами только вам в Telegram.','ЛИЧНЫЕ АРХИВЫ',[
      linkButton('Место и очистка','storage','secondary'),linkButton('Настройки','settings','quiet')]);
    if(!exportsReady(data)){
      replace(root,heading,notice(data?.available===false?'Выгрузки ещё не подключены. На сервере нужно настроить отдельное хранилище и подтвердить сессию Telegram.':'Не удалось проверить состояние выгрузок. Обновите данные перед изменениями.','warn'));
      return;
    }
    let locked=false,changed=false;
    const controls=[],updates=[];
    const control=node=>{controls.push(node);return node;};
    const refreshButtons=()=>updates.forEach(update=>update());
    const dirty=value=>{changed=value;markDirty(value);refreshButtons();};
    async function submit(action,payload){
      if(locked||!isCurrent())return;
      locked=true;controls.forEach(node=>{node.disabled=true;});
      try{
        await saveExport(action,payload,data.revision);
        if(!isCurrent())return;
        markDirty(false);
        notify(action==='exports.request'?'Выгрузка поставлена в очередь. Доставка пока не подтверждена.':'Выбор чата и расписание сохранены.');
        await reloadExports();
      }catch(error){
        // A missing reply is not proof of failure. Keep actions locked until a fresh read.
        if(isCurrent())reportExportError(error);
      }
    }
    const newChats=data.catalog.filter(item=>!data.chats.some(chat=>chat.id===item.id));
    const addition=[];
    if(newChats.length&&data.chats.length<30){
      const choose=control(el('select',{'aria-label':'Новый чат для выгрузок'},newChats.map(item=>el('option',{value:item.id},`${item.name} · ${kindName(item.kind)}`))));
      const add=control(button('Подключить выбранный чат',()=>{
        if(!changed&&newChats.some(item=>item.id===choose.value))return submit('exports.select',{id:choose.value,enabled:true,scheduled:false});
      },'secondary'));
      updates.push(()=>{choose.disabled=locked||changed;add.disabled=locked||changed;});
      addition.push(field('Добавить чат',choose),el('p',{class:'field-hint'},'Сначала подключите чат, затем запросите выгрузку. Регулярные выгрузки включаются отдельно.'),add);
    }else addition.push(notice(data.chats.length>=30?'Подключено 30 чатов — это текущий предел.':data.catalog.length?'Все доступные чаты уже добавлены.':'Список чатов ещё не получен. Обновите данные после подключения сессии Telegram.'));
    const editor=el('div',{});
    if(data.chats.length){
      const select=control(el('select',{'aria-label':'Настройка подключённого чата'},data.chats.map(chat=>el('option',{value:chat.id},`${chat.name} · ${chat.enabled?(chat.scheduled?'со сводками':'вручную'):'выключен'}`))));
      const form=el('div',{});
      updates.push(()=>{select.disabled=locked||changed;});
      function edit(){
        const chat=data.chats.find(item=>item.id===select.value);
        if(!chat)return;
        const enabled=control(el('input',{type:'checkbox',checked:chat.enabled,'aria-label':'Разрешить выгрузки этого чата'}));
        const scheduled=control(el('input',{type:'checkbox',checked:chat.scheduled,'aria-label':'Повторять вместе со сводками'}));
        const save=control(button('Сохранить настройки',()=>{
          if(changed)return submit('exports.select',{id:chat.id,enabled:enabled.checked,scheduled:scheduled.checked});
        },'secondary'));
        const reset=control(button('Отменить изменения',()=>{if(locked)return;enabled.checked=chat.enabled;scheduled.checked=chat.scheduled;update();},'quiet'));
        const request=control(button('Запросить выгрузку сейчас',()=>{
          if(!changed&&chat.enabled)return submit('exports.request',{id:chat.id});
        },''));
        const update=()=>{scheduled.disabled=locked||!enabled.checked;dirty(enabled.checked!==chat.enabled||scheduled.checked!==chat.scheduled);};
        updates.push(()=>{save.disabled=locked||!changed;reset.disabled=locked||!changed;request.disabled=locked||changed||!chat.enabled;});
        enabled.addEventListener('change',update);scheduled.addEventListener('change',update);
        replace(form,el('label',{class:'recipient-choice'},enabled,el('span',{},'Разрешить выгрузки этого чата')),
          el('label',{class:'recipient-choice'},scheduled,el('span',{},'Повторять вместе со сводками')),
          el('p',{class:'field-hint'},'06:00, 15:00 и 21:00 по Москве. При выключенных выгрузках расписание не запускается.'),
          notice('Изменение настройки остановит незавершённые выгрузки этого чата. Уже доставленные части останутся в Telegram.'),
          el('div',{class:'button-group'},save,reset,request));
        update();
      }
      select.addEventListener('change',()=>{if(!locked&&!changed)edit();});
      editor.append(field('Настройка чата',select),form);edit();
    }else editor.append(notice('Подключите первый чат, чтобы выбрать расписание и запросить его историю.'));
    const jobs=data.jobs.map(job=>{
      const status=exportStatus(job);
      return el('li',{class:'list-item'},el('div',{},el('h3',{},job.name),notice(status.label,status.tone),
        el('p',{class:'field-hint'},status.description),
        el('p',{class:'field-hint'},`История до ${cutoffLabel(job.cutoff)} · частей подготовлено: ${job.part_count} · отправлено: ${job.sent_parts}`)));
    });
    replace(root,heading,notice('Выгрузка содержит доступный текст до момента запроса. Большая история собирается частями; медиафайлы не включаются. Файлы доставляются только владельцу через бота.'),
      card('Чаты для выгрузок','◫',addition),card('Выбор и расписание','◷',editor),
      card('Последние выгрузки','↗',jobs.length?el('ul',{class:'list'},jobs):notice('Выгрузок ещё нет. После запроса здесь появится состояние подготовки и доставки.')));
    refreshButtons();
  }
  return {renderExports};
}
