/* Owner conversation view. Only server-confirmed history is displayed as saved. */
import {replyModelName} from './api.mjs';
const MAX_TEXT=3500;
const integer=value=>Number.isSafeInteger(value)&&value>=0;
export function assistantChatReady(value){
  return typeof value?.available==='boolean'&&typeof value.busy==='boolean'&&integer(value?.revision)&&Array.isArray(value.messages)&&value.messages.length<=40&&value.messages.length%2===0&&
    value.messages.every((message,index)=>message&&message.role===(index%2?'assistant':'user')&&typeof message.text==='string'&&message.text.trim()&&message.text.length<=4000&&!message.text.includes('\0'));
}
export function assistantContextCopy(value){
  if(!integer(value?.context_pairs_used)||!integer(value.context_pairs_total)||value.context_pairs_used>value.context_pairs_total)return '';
  return value.context_pairs_used===value.context_pairs_total?'':
    `В последнем ответе учтено ${value.context_pairs_used} из ${value.context_pairs_total} предыдущих обменов сообщениями.`;
}
export function createAssistantView(ui){
  const {el,button,linkButton,intro,notice,field,replace,root,notify,safeMessage,markDirty,isCurrent,send,read,clear,voice}=ui;
  let speechPlayers=[];
  function dispose(){speechPlayers.forEach(player=>player.dispose());speechPlayers=[];}
  function renderAssistant(data,settings={}){
    dispose();
    const heading=intro('Помощник','Обсудим задачу, подготовим текст или составим план.','ВАШ ЛИЧНЫЙ ДИАЛОГ');
    heading.classList?.add('assistant-intro');
    const destinations=el('div',{class:'assistant-shortcuts'},linkButton('Найти в переписках и файлах','search','quiet'));
    if(!assistantChatReady(data)){
      replace(root,heading,destinations,notice('Разговор пока недоступен. Обновите данные или проверьте подключение в настройках.','warn'),linkButton('Настройки','settings','secondary'));
      return;
    }
    let snapshot=data,busy=false,uncertain=false,pendingSubmission=null,voiceBox=null;
    const history=el('div',{class:'assistant-history',role:'log','aria-label':'Разговор с помощником','aria-live':'off'});
    const context=el('p',{class:'field-hint assistant-context'}),feedback=el('div',{'aria-live':'polite'}),serverState=el('div');
    const input=el('textarea',{maxlength:MAX_TEXT,rows:3,placeholder:'Напишите, что нужно сделать…','aria-label':'Сообщение помощнику'});
    const counter=el('span',{class:'field-hint','aria-live':'off'},'0 / '+MAX_TEXT);
    let model=['auto','luna','sol'].includes(settings.owner_model)?settings.owner_model:'auto';
    const mode=el('select',{'aria-label':'Режим помощника'},[['auto','Авто'],['luna','Стандартный'],['sol','Для сложных задач']].map(([id,label])=>el('option',{value:id,selected:id===model},replyModelName(settings.reply_models?.[id],label))));
    mode.addEventListener('change',()=>{model=mode.value;});
    const controls=[];
    const control=node=>{controls.push(node);return node;};
    const hasText=()=>Boolean(input.value.trim())&&input.value.length<=MAX_TEXT;
    const update=()=>{
      input.disabled=busy;mode.disabled=busy;
      if(voiceBox)voiceBox.disabled=busy||ui.canAsk===false||snapshot.available===false;
      controls.forEach(node=>{node.disabled=busy;});
      sendButton.disabled=busy||snapshot.busy||uncertain||!hasText()||ui.canAsk===false||snapshot.available===false;
      newChat.disabled=busy||snapshot.busy||snapshot.messages.length===0;
      counter.textContent=input.value.length+' / '+MAX_TEXT;
      suggestions.hidden=snapshot.messages.length>0||Boolean(input.value.trim());
      replace(serverState,(ui.canAsk===false||snapshot.available===false)&&notice('Ответы помощника пока выключены. Проверьте подключение в настройках.','warn'),
        snapshot.busy&&notice('Предыдущий запрос ещё выполняется. Нажмите «Проверить разговор», чтобы получить его состояние.','warn'));
    };
    const bubble=(role,text,extra='',speechId=null)=>{
      const item=el('article',{class:'assistant-message '+role+(extra?' '+extra:'')},
        el('span',{class:'assistant-message-author'},role==='user'?'Вы':'Помощник'),el('div',{class:'assistant-message-text'},text));
      if(role==='assistant'&&typeof speechId==='string'&&ui.speech){
        const player=ui.speech(speechId);speechPlayers.push(player);item.append(player.node);
      }
      return item;
    };
    function showHistory(){
      dispose();
      replace(history,snapshot.messages.map(message=>bubble(message.role,message.text,'',message.speech_id)));
      context.textContent=assistantContextCopy(snapshot);
      history.scrollTop=history.scrollHeight;
      update();
    }
    function failure(error){
      if(!isCurrent())return;
      uncertain=true;
      replace(feedback,notice(safeMessage(error),'error'),el('p',{class:'field-hint'},'Повторный платный запрос не запускался. Сначала проверьте сохранённый разговор.'));
    }
    async function refresh(){
      if(busy||!isCurrent())return;
      busy=true;update();
      try{
        const fresh=await read();if(!isCurrent())return;
        if(!assistantChatReady(fresh))throw {code:'unknown'};
        const recovered=pendingSubmission&&fresh.revision>pendingSubmission.revision&&fresh.messages.at(-2)?.text===pendingSubmission.text;
        if(recovered){if(input.value===pendingSubmission.raw){input.value='';markDirty(false);}pendingSubmission=null;}
        snapshot=fresh;uncertain=false;showHistory();replace(feedback,notice(recovered?'Ответ предыдущего запроса получен из сохранённого разговора. Новый запрос к ИИ не выполнялся.':'Сохранённый разговор обновлён. Новый запрос к ИИ не выполнялся.'));
      }catch(error){failure(error);}
      finally{if(isCurrent()){busy=false;update();}}
    }
    async function submit(){
      if(busy||snapshot.busy||!isCurrent()||!hasText()||ui.canAsk===false||snapshot.available===false)return;
      if(uncertain){replace(feedback,notice('Сначала нажмите «Проверить разговор», чтобы увидеть состояние предыдущего запроса.','warn'));return;}
      const text=input.value.trim(),revision=snapshot.revision;
      pendingSubmission={text,raw:input.value,revision};
      busy=true;replace(feedback);update();
      history.append(bubble('user',text,'pending'),el('div',{class:'assistant-thinking',role:'status'},'Помощник готовит ответ…'));
      history.scrollTop=history.scrollHeight;
      try{
        const result=await send({text,model,conversation:true},revision);if(!isCurrent())return;
        const next=result?.conversation;
        if(!assistantChatReady(next)||next.revision<=revision||next.messages.at(-2)?.text!==text)throw {code:'unknown'};
        snapshot=next;if(input.value===pendingSubmission.raw){input.value='';markDirty(false);}pendingSubmission=null;showHistory();history.scrollTop=history.scrollHeight;notify('Ответ помощника готов.');
      }catch(error){if(isCurrent()){showHistory();failure(error);}}
      finally{if(isCurrent()){busy=false;update();input.focus?.();}}
    }
    const sendButton=control(button('Отправить',submit,'primary',{'aria-label':'Отправить сообщение помощнику'}));
    const check=control(button('Проверить разговор',refresh,'quiet'));
    const newChat=control(button('Новый разговор',async()=>{
      if(busy||snapshot.busy||!isCurrent())return;
      const revision=snapshot.revision;busy=true;update();
      try{
        const result=await clear(revision);if(!isCurrent()||result===null)return;
        const fresh=result?.conversation;
        if(!assistantChatReady(fresh)||fresh.revision<=revision||fresh.messages.length)throw {code:'unknown'};
        snapshot=fresh;uncertain=false;pendingSubmission=null;input.value='';markDirty(false);showHistory();replace(feedback);notify('Начат новый разговор.');
      }catch(error){failure(error);}
      finally{if(isCurrent()){busy=false;update();}}
    },'quiet'));
    const prompts=[['Составить сообщение','Помоги составить сообщение. Кому пишем и что нужно передать: '],['Разобрать задачу','Помоги разобраться с задачей. Условия и результат, который мне нужен: '],['Составить план','Помоги составить план. Моя цель и доступное время: ']];
    const suggestions=el('div',{class:'assistant-prompts'},prompts.map(([label,text])=>control(button(label,()=>{if(busy)return;input.value=text;markDirty(true);update();input.focus?.();},'quiet'))));
    input.addEventListener('input',()=>{markDirty(Boolean(input.value.trim()));update();});
    input.addEventListener('keydown',event=>{if(event.key==='Enter'&&(event.ctrlKey||event.metaKey)){event.preventDefault();void submit();}});
    const preferences=el('details',{class:'assistant-preferences'},el('summary',{},'Настройки разговора'),field('Режим ответа',mode),
      el('p',{class:'field-hint'},'Авто выбирает режим по задаче. Выбор режима не обещает разницу в цене.'),linkButton('Личная справка','context/personal','quiet'));
    if(ui.canAsk!==false&&snapshot.available!==false&&voice)voiceBox=el('fieldset',{class:'assistant-voice','aria-label':'Голосовой ввод'},voice(input,MAX_TEXT));
    const composer=el('div',{class:'assistant-composer'},field('Ваше сообщение',input),
      serverState,
      voiceBox,el('div',{class:'assistant-compose-actions'},counter,sendButton),preferences);
    replace(root,heading,el('section',{class:'card assistant-chat'},history,context,feedback,composer,suggestions,
      el('div',{class:'assistant-footer'},check,newChat)),
      el('p',{class:'field-hint assistant-scope'},'Этот разговор видите только вы. Помощник готовит ответ; действия с людьми, встречами и файлами доступны в соответствующих разделах.'),destinations);
    showHistory();
  }
  return {renderAssistant,dispose};
}
