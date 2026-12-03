/* Explicit owner playback. Text and answer identity stay in the existing chat. */
export const MAX_SPEECH_BYTES = 5760044;
export const SYNTHETIC_VOICE_DISCLOSURE = 'Синтетический голос ИИ. Текст ответа остаётся в чате.';

export function speechProblem(error) {
  return ({
    speech_text_limit:'Этот ответ длиннее 1800 символов. Озвучивание доступно для коротких ответов; полный текст остаётся в чате.',
    speech_monthly_limit:'Лимит расходов на озвучивание за месяц исчерпан. Текст ответа остаётся доступен.',
    speech_window_limit:'Временный лимит расходов на озвучивание исчерпан. Текст ответа остаётся доступен.',
    speech_daily_limit:'На сегодня достигнут предел попыток озвучивания. Текст ответа остаётся доступен.',
    speech_already_attempted:'Этот ответ уже пытались озвучить. Повторная платная генерация не запускается; текст остаётся в чате.',
    speech_stale:'Доступ или история чата изменились. Обновите страницу.',
    speech_busy:'Другая запись ещё готовится. Текст ответа остаётся доступен.',
    speech_disabled:'Озвучивание сейчас выключено. Текст ответа остаётся доступен.',
    speech_model_expired:'Озвучивание временно недоступно: требуется обновление голосовой модели.',
  })[error?.code] || 'Не удалось подтвердить озвучивание. Запрос не повторяется автоматически; текст ответа остаётся в чате.';
}

export function createSpeechPlayback({answerId,synthesize,isCurrent=()=>true,onError=()=>{}}) {
  const node=document.createElement('section');node.className='speech-output';
  node.setAttribute('aria-label','Озвучивание ответа');
  const label=document.createElement('p');label.className='field-hint';label.textContent=SYNTHETIC_VOICE_DISCLOSURE;
  const button=document.createElement('button');button.type='button';button.className='button quiet';button.textContent='Озвучить';
  const status=document.createElement('p');status.className='field-hint';status.setAttribute('role','status');status.setAttribute('aria-live','polite');
  node.append(label,button,status);
  let disposed=false,used=false,pending=null,audio=null,objectUrl=null;
  const current=()=>{try{return !disposed&&isCurrent()===true;}catch{return false;}};
  const release=()=>{
    if(audio){audio.pause();audio.removeAttribute('src');audio.load();audio.remove();audio=null;}
    if(objectUrl){URL.revokeObjectURL(objectUrl);objectUrl=null;}
  };
  const close=()=>{pending?.abort();pending=null;release();if(used){button.disabled=true;status.textContent='Воспроизведение закрыто. Текст ответа остаётся в чате.';}};
  button.addEventListener('click',async()=>{
    if(used||!current())return;
    used=true;button.disabled=true;pending=new AbortController();const request=pending;
    status.textContent='Готовим озвучивание…';
    try{
      const blob=await synthesize(answerId,request.signal);
      if(!current()||request.signal.aborted||pending!==request)return;
      if(!(blob instanceof Blob)||blob.type!=='audio/wav'||blob.size<44||blob.size>MAX_SPEECH_BYTES)throw new Error('invalid audio');
      const prefix=new Uint8Array(await blob.slice(0,12).arrayBuffer());
      if(!current()||request.signal.aborted||pending!==request)return;
      if(String.fromCharCode(...prefix.slice(0,4))!=='RIFF'||String.fromCharCode(...prefix.slice(8,12))!=='WAVE')throw new Error('invalid audio');
      objectUrl=URL.createObjectURL(blob);audio=document.createElement('audio');audio.controls=true;audio.preload='metadata';audio.src=objectUrl;
      audio.setAttribute('aria-label','Прослушать синтетический голос ИИ');
      audio.addEventListener('error',()=>{release();if(current())status.textContent='Этот клиент не смог воспроизвести запись. Текст ответа остаётся в чате.';});
      node.append(audio);button.hidden=true;status.textContent='Готово. Нажмите воспроизведение.';
    }catch(error){
      if(!current()||request.signal.aborted||pending!==request)return;
      release();status.textContent=speechProblem(error);onError(error);
    }finally{if(pending===request)pending=null;}
  });
  const hide=()=>{if(document.hidden)close();};document.addEventListener('visibilitychange',hide);
  return {node,dispose(){disposed=true;close();document.removeEventListener('visibilitychange',hide);node.replaceChildren();}};
}
