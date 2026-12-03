/* Audio remains in this page until an explicit transcription request. */
export const MAX_VOICE_BYTES = 5 * 1024 * 1024;
export const MAX_VOICE_SECONDS = 60;
const RECORDING_TYPES = ['audio/webm;codecs=opus','audio/ogg;codecs=opus','audio/mp4'];
export function recordingType(Recorder) {
  if (!Recorder || typeof Recorder.isTypeSupported !== 'function') return '';
  return RECORDING_TYPES.find(type => { try { return Recorder.isTypeSupported(type); } catch { return false; } }) || '';
}
export function voiceProblem(error) {
  return ({NotAllowedError:'Доступ к микрофону не разрешён. Разрешите его в настройках Telegram или браузера; также можно отправить голосовое в чат бота.',
    NotFoundError:'Микрофон не найден. Подключите его или отправьте голосовое в чат бота.',
    NotReadableError:'Микрофон занят или недоступен. Закройте другое приложение записи и попробуйте снова.',
    SecurityError:'Этот клиент Telegram не разрешил микрофон внутри мини-приложения. Можно отправить голосовое в чат бота.',
    NotSupportedError:'Этот клиент не поддерживает подходящий формат записи. Можно отправить голосовое в чат бота.'})[error?.name] || 'Не удалось записать звук. Попробуйте снова или отправьте голосовое в чат бота.';
}
export class VoiceRecorder {
  constructor({mediaDevices=globalThis.navigator?.mediaDevices, Recorder=globalThis.MediaRecorder, changed=()=>{}, now=()=>performance.now(), timer=(fn,ms)=>globalThis.setTimeout(fn,ms), clear=id=>globalThis.clearTimeout(id)}={}) {
    Object.assign(this,{mediaDevices,Recorder,changed,now,timer,clear});
    this.state='idle';this.generation=0;this.stream=null;this.recorder=null;this.blob=null;this.chunks=[];this.bytes=0;this.timerId=null;this.disposed=false;
  }
  notify(state,message='') { this.state=state;this.message=message;if(!this.disposed)this.changed(this); }
  release() { this.clear(this.timerId);this.timerId=null;for(const track of this.stream?.getTracks?.()||[])track.stop();this.stream=null; }
  reset(message='') {
    this.generation++;const recorder=this.recorder;this.recorder=null;
    if(recorder){recorder.ondataavailable=null;recorder.onstop=null;recorder.onerror=null;try{if(recorder.state!=='inactive')recorder.stop();}catch{}}
    this.release();this.chunks=[];this.bytes=0;this.blob=null;this.notify('idle',message);
  }
  async start() {
    if(this.disposed||!['idle','error','preview'].includes(this.state))return;
    this.reset();const gen=this.generation;const mimeType=recordingType(this.Recorder);
    if(!mimeType||!this.mediaDevices?.getUserMedia){this.notify('error',voiceProblem({name:'NotSupportedError'}));return;}
    this.notify('requesting','Разрешите использование микрофона в появившемся запросе.');
    try {
      const stream=await this.mediaDevices.getUserMedia({audio:true,video:false});
      if(this.disposed||gen!==this.generation){for(const track of stream.getTracks())track.stop();return;}
      this.stream=stream;const recorder=new this.Recorder(stream,{mimeType,audioBitsPerSecond:64000});this.recorder=recorder;
      recorder.ondataavailable=event=>{
        if(gen!==this.generation||this.disposed||!event.data?.size)return;
        this.bytes+=event.data.size;
        if(this.bytes>MAX_VOICE_BYTES){this.reset();this.notify('error','Запись превысила 5 МБ и удалена. Запишите более короткое сообщение.');return;}
        this.chunks.push(event.data);
      };
      recorder.onerror=event=>{if(gen!==this.generation||this.disposed)return;this.reset();this.notify('error',voiceProblem(event.error));};
      recorder.onstop=()=>{
        if(gen!==this.generation||this.disposed)return;
        this.release();this.recorder=null;
        const blob=new Blob(this.chunks,{type:recorder.mimeType||mimeType});this.chunks=[];
        if(!blob.size||blob.size>MAX_VOICE_BYTES){this.blob=null;this.notify('error','В записи нет доступного звука. Попробуйте записать ещё раз.');return;}
        this.blob=blob;this.notify('preview');
      };
      recorder.start(250);this.startedAt=this.now();this.notify('recording');
      // Stop slightly before the server's strict 60-second bound, allowing an encoder tail.
      this.timerId=this.timer(()=>this.stop(),59000);
    } catch(error) {if(gen!==this.generation||this.disposed)return;this.reset();this.notify('error',voiceProblem(error));}
  }
  stop() {
    if(this.state!=='recording'||!this.recorder)return;
    this.notify('stopping','Завершаем запись…');
    try{this.recorder.stop();this.release();}catch(error){this.reset();this.notify('error',voiceProblem(error));}
  }
  dispose(){this.reset();this.disposed=true;this.changed=()=>{};}
}

export function createVoiceInput({purpose,onText,transcribe,onError=()=>{},openChat=null}) {
  const node=document.createElement('section');node.className='voice-input';node.setAttribute('aria-label','Голосовой ввод');
  let objectUrl=null,audioElement=null,clock=null,upload=null,disposed=false,used=false;
  const make=(tag,text='',className='')=>{const element=document.createElement(tag);element.textContent=text;if(className)element.className=className;return element;};
  const addButton=(label,fn,kind='secondary')=>{const button=make('button',label,'button '+kind);button.type='button';button.addEventListener('click',fn);return button;};
  const revoke=()=>{if(audioElement){audioElement.pause();audioElement.removeAttribute('src');audioElement.load();audioElement=null;}if(objectUrl){URL.revokeObjectURL(objectUrl);objectUrl=null;}clearInterval(clock);clock=null;};
  const cancel=()=>{upload?.abort();upload=null;used=false;revoke();recorder.reset('Запись удалена. Ничего не добавлено в форму.');};
  const recorder=new VoiceRecorder({changed:render});
  const supported=globalThis.isSecureContext===true&&!!globalThis.navigator?.mediaDevices?.getUserMedia&&!!recordingType(globalThis.MediaRecorder);
  async function send(){
    if(disposed||used||!recorder.blob||recorder.state!=='preview')return;
    used=true;upload=new AbortController();const pending=upload;const blob=recorder.blob;
    recorder.notify('sending','Расшифровываем. Повторный запрос автоматически не отправляется.');
    try{
      const text=await transcribe(blob,purpose,pending.signal);
      if(disposed||pending.signal.aborted||upload!==pending)return;
      if(typeof text!=='string'||!text.trim()||text.length>4096)throw new Error('invalid transcript');
      onText(text);revoke();recorder.reset('Текст добавлен в форму. Проверьте его перед отправкой.');
    }catch(error){
      if(disposed||pending.signal.aborted||upload!==pending)return;
      revoke();recorder.reset();recorder.notify('error','Не удалось подтвердить расшифровку. Этот запрос не повторяется. Можно ввести текст вручную или сделать новую запись.');onError(error);
    }finally{if(upload===pending)upload=null;}
  }
  function render(){
    if(disposed)return;revoke();node.replaceChildren();
    node.append(make('h3','Голосовой ввод'),make('p','До 60 секунд и 5 МБ. Запись отправится на расшифровку только по вашей кнопке.','field-hint'));
    const status=make('p',recorder.message||'','voice-status');status.setAttribute('role','status');status.setAttribute('aria-live','polite');node.append(status);
    const controls=make('div','','button-group');node.append(controls);
    if(!supported){status.textContent='Запись недоступна в этом клиенте. Можно ввести текст или отправить голосовое в чат бота.';if(openChat)controls.append(addButton('Открыть чат бота',openChat,'quiet'));return;}
    if(['idle','error'].includes(recorder.state)){controls.append(addButton('Записать голосом',()=>{used=false;recorder.start();},'quiet'));return;}
    if(recorder.state==='requesting'){controls.append(addButton('Назад',cancel));return;}
    if(recorder.state==='recording'){
      const tick=()=>{status.textContent='● Идёт запись · '+Math.min(59,Math.floor((recorder.now()-recorder.startedAt)/1000))+' / 60 сек.';};tick();clock=setInterval(tick,500);
      controls.append(addButton('Остановить',()=>recorder.stop(),'quiet'),addButton('Удалить запись',cancel));return;
    }
    if(recorder.state==='stopping'){controls.append(addButton('Удалить запись',cancel));return;}
    if(recorder.state==='preview'){
      status.textContent='Прослушайте запись. После расшифровки вы сможете исправить текст.';
      objectUrl=URL.createObjectURL(recorder.blob);audioElement=document.createElement('audio');audioElement.controls=true;audioElement.preload='metadata';audioElement.src=objectUrl;audioElement.setAttribute('aria-label','Прослушать вашу запись');node.insertBefore(audioElement,controls);
      controls.append(addButton('Расшифровать',send,'quiet'),addButton('Записать заново',()=>{used=false;recorder.start();}),addButton('Удалить запись',cancel));return;
    }
    if(recorder.state==='sending')controls.append(addButton('Закрыть расшифровку',cancel));
  }
  const hide=()=>{if(document.hidden){cancel();}};document.addEventListener('visibilitychange',hide);
  render();
  return {node,dispose(){disposed=true;upload?.abort();upload=null;revoke();recorder.dispose();document.removeEventListener('visibilitychange',hide);node.replaceChildren();}};
}
