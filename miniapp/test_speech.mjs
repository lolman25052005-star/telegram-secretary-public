import test from 'node:test';
import assert from 'node:assert/strict';
import {createSpeechPlayback,MAX_SPEECH_BYTES,SYNTHETIC_VOICE_DISCLOSURE,speechProblem} from './speech.mjs';

const wav=()=>new Blob(['RIFF',new Uint8Array(4),'WAVE',new Uint8Array(40)],{type:'audio/wav'});
function fixture(t,{synthesize,isCurrent}={}){
  class Element {
    constructor(tag){this.tag=tag;this.children=[];this.listeners={};this.attrs={};this.textContent='';}
    append(...children){for(const child of children){child.parent=this;this.children.push(child);}}
    replaceChildren(...children){this.children=[];this.append(...children);}
    setAttribute(name,value){this.attrs[name]=value;}
    removeAttribute(name){delete this.attrs[name];if(name==='src')this.src='';}
    addEventListener(name,handler){this.listeners[name]=handler;}
    remove(){if(this.parent)this.parent.children=this.parent.children.filter(x=>x!==this);}
    pause(){this.paused=true;}
    load(){this.loaded=true;}
  }
  const oldDocument=globalThis.document,create=URL.createObjectURL,revoke=URL.revokeObjectURL;
  const calls=[],created=[],revoked=[],errors=[],handlers={};
  const document={hidden:false,createElement:tag=>new Element(tag),addEventListener:(name,fn)=>{handlers[name]=fn;},removeEventListener:name=>{delete handlers[name];}};
  globalThis.document=document;
  URL.createObjectURL=blob=>{created.push(blob);return 'blob:synthetic-test';};
  URL.revokeObjectURL=url=>revoked.push(url);
  const view=createSpeechPlayback({answerId:'42',synthesize:async(...args)=>{calls.push(args);return synthesize?synthesize(...args):wav();},isCurrent:isCurrent||(()=>true),onError:error=>errors.push(error)});
  t.after(()=>{view.dispose();globalThis.document=oldDocument;URL.createObjectURL=create;URL.revokeObjectURL=revoke;});
  const button=view.node.children.find(x=>x.tag==='button');
  return {view,calls,created,revoked,errors,button,document,handlers,
    click:()=>button.listeners.click(),status:()=>view.node.children.find(x=>x.attrs.role==='status')?.textContent,
    audio:()=>view.node.children.find(x=>x.tag==='audio')};
}

test('speech only starts on explicit click; text identity only and clear synthetic disclosure',async t=>{
  const f=fixture(t);assert.equal(f.calls.length,0);assert.equal(f.view.node.children[0].textContent,SYNTHETIC_VOICE_DISCLOSURE);
  await f.click();assert.equal(f.calls.length,1);assert.equal(f.calls[0][0],'42');assert.ok(f.calls[0][1] instanceof AbortSignal);
  assert.equal(f.audio().controls,true);assert.notEqual(f.audio().autoplay,true);assert.match(f.audio().attrs['aria-label'],/синтетический/);
  assert.equal(f.created.length,1);await f.click();assert.equal(f.calls.length,1);
});

test('double clicks never queue or repeat a paid request',async t=>{
  let resolve;const f=fixture(t,{synthesize:()=>new Promise(done=>{resolve=done;})});
  const pending=f.click();await f.click();assert.equal(f.calls.length,1);assert.equal(f.button.disabled,true);
  resolve(wav());await pending;assert.equal(f.calls.length,1);
});

test('failed response is not replayed and provider text is not displayed',async t=>{
  const f=fixture(t,{synthesize:async()=>{throw Object.assign(new Error('private provider error'),{code:'speech_already_attempted'});}});
  await f.click();await f.click();assert.equal(f.calls.length,1);assert.match(f.status(),/уже пытались/);assert.doesNotMatch(f.status(),/private provider/);assert.equal(f.created.length,0);
  assert.equal(MAX_SPEECH_BYTES,5760044);assert.match(speechProblem({code:'speech_text_limit'}),/1800/);
});

test('dispose aborts pending response and no object URL survives a late result',async t=>{
  let resolve;const f=fixture(t,{synthesize:()=>new Promise(done=>{resolve=done;})});
  const pending=f.click();const signal=f.calls[0][1];f.view.dispose();assert.equal(signal.aborted,true);
  resolve(wav());await pending;assert.equal(f.created.length,0);assert.equal(f.view.node.children.length,0);assert.equal(f.handlers.visibilitychange,undefined);
});

test('stale owner or screen does not expose late private audio',async t=>{
  let active=true,resolve;const f=fixture(t,{isCurrent:()=>active,synthesize:()=>new Promise(done=>{resolve=done;})});
  const pending=f.click();active=false;resolve(wav());await pending;assert.equal(f.created.length,0);assert.equal(f.audio(),undefined);
});

test('hiding page pauses player and releases private blob URL',async t=>{
  const f=fixture(t);await f.click();const player=f.audio();f.document.hidden=true;f.handlers.visibilitychange();
  assert.equal(player.paused,true);assert.deepEqual(f.revoked,['blob:synthetic-test']);assert.equal(f.audio(),undefined);await f.click();assert.equal(f.calls.length,1);
});

test('JSON and malformed audio never reach a player',async t=>{
  const f=fixture(t,{synthesize:async()=>new Blob(['untrusted error body'],{type:'application/json'})});
  await f.click();assert.equal(f.created.length,0);assert.equal(f.errors.length,1);assert.doesNotMatch(f.status(),/untrusted/);
});

test('oversized WAV response never creates an object URL',async t=>{
  const f=fixture(t,{synthesize:async()=>new Blob([new Uint8Array(MAX_SPEECH_BYTES+1)],{type:'audio/wav'})});
  await f.click();assert.equal(f.created.length,0);assert.equal(f.errors.length,1);await f.click();assert.equal(f.calls.length,1);
});

test('WAV MIME alone does not accept a non-WAV body',async t=>{
  const f=fixture(t,{synthesize:async()=>new Blob([new Uint8Array(48)],{type:'audio/wav'})});
  await f.click();assert.equal(f.created.length,0);assert.equal(f.errors.length,1);
});
