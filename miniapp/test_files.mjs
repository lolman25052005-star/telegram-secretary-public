import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createDialogBrowser} from './contacts.mjs';
import {runInNewContext} from 'node:vm';
import {ApiError,normalizedRoute,freshnessLabel,formatDate} from './api.mjs';

async function extract(name){
  const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8'),needle=(source.includes('async function '+name+'(')?'async ':'')+'function '+name+'(',start=source.indexOf(needle);
  assert.ok(start>=0,name);const following=source.slice(start+needle.length),match=/\n(?:async )?function |\n\$\('back'\)/.exec(following);assert.ok(match,name);return source.slice(start,start+needle.length+match.index);
}
function fixture(){
  const nodes=[],actions=[],navigated=[],errors=[];
  const el=(tag,attrs={},...children)=>{
    const node={tag,attrs,children:children.flat(Infinity).filter(x=>x!=null&&x!==false),listeners:{},value:attrs.value||'',disabled:Boolean(attrs.disabled),textContent:'',
      addEventListener(key,fn){this.listeners[key]=fn;},setAttribute(key,value){this.attrs[key]=value;},removeAttribute(key){delete this.attrs[key];},
      append(...values){this.children.push(...values.flat(Infinity));},replaceChildren(...values){this.children=values.flat(Infinity);},closest(){return null;},focus(){}};
    for(const [key,value]of Object.entries(attrs))if(key.startsWith('on'))node.listeners[key.slice(2).toLowerCase()]=value;
    nodes.push(node);return node;
  };
  const root=el('main'),state={generation:1,authenticated:true,dirty:false,controller:{signal:undefined},fileReturn:'files/dialog/person_a'};
  const button=(text,click,kind='',attrs={})=>el('button',{...attrs,onClick:click,class:kind},text);
  const context={createDialogBrowser,state,root,el,button,normalizedRoute,ApiError,formatDate,freshnessLabel,setTimeout,clearTimeout,URL,
    current:gen=>state.authenticated&&state.generation===gen,rows:items=>Array.isArray(items)?items:[],
    trackedArea:(value,max)=>el('textarea',{value,maxlength:max}),field:(label,input,hint)=>el('field',{},label,input,hint),
    notice:(text,kind)=>el('notice',{kind},text),intro:(...children)=>el('intro',{},children),card:(...children)=>el('card',{},children),
    empty:(...children)=>el('empty',{},children),pill:(text,kind)=>el('pill',{kind},text),metadata:items=>el('metadata',{},items),
    replace:(target,...children)=>target.replaceChildren(...children),list:(items,render,fallback)=>items.length?el('ul',{},items.map(render)):fallback,
    linkButton:(text,route,kind)=>button(text,()=>navigated.push(route),kind),navigate:route=>navigated.push(route),toast:()=>{},
    requestError:error=>errors.push(error),mutate:async(...args)=>actions.push(args),
    actionButton:(label,action,payload,revision,options,kind)=>button(label,()=>actions.push({action,payload,revision,options}),kind)};
  const click=async node=>{if(!node.disabled)await node.listeners.click?.({preventDefault(){}});};
  return {context,nodes,actions,navigated,errors,state,root,click};
}
async function view(name,f){
  const helpers=['byteLabel','fileState','fileSource','fileSources'];
  return runInNewContext((await Promise.all([...helpers,name].map(extract))).join('\n')+'\n'+name,f.context);
}
function text(node){return typeof node==='string'?node:node&&typeof node==='object'?String(node.textContent||'')+(node.children||[]).map(text).join(' '):'';}

test('file routes preserve dialog scope and select exact backend endpoints',async()=>{
  for(const route of ['files','files/file_1','files/dialog/person_a'])assert.equal(normalizedRoute(route),route);
  for(const route of ['files/dialog','files/dialog/a/b','files/dialog/..','files/dialog/%2F'])assert.equal(normalizedRoute(route),'overview');
  const calls=[],rendered=[],state={authenticated:true,generation:0,client:{get:async path=>{calls.push(path);return {};}}},no=()=>{};
  const load=runInNewContext((await extract('loadRoute'))+'\nloadRoute',{state,AbortController,normalizedRoute,freshnessLabel,disposeVoice:no,disposeHome:no,renderNavigation:no,root:{setAttribute:no,focus:no},replace:no,el:no,routeParts:route=>route.split('/'),current:gen=>gen===state.generation,renderFiles:(_data,scope)=>rendered.push(scope),renderFileDetail:()=>rendered.push('detail'),setConnection:no,$:()=>({}),window:{scrollTo:no},requestError:error=>{throw error;},intro:no});
  await load('files');await load('files/dialog/person_a');await load('files/file_1');
  assert.deepEqual(calls,['/files?offset=0','/files?dialog=person_a&offset=0','/files?id=file_1']);
  assert.deepEqual(rendered,['','person_a','detail']);
  state.fileSource='gmail';await load('files');assert.equal(calls.at(-1),'/files?offset=0&source=gmail');
  await load('files/dialog/person_a');assert.equal(state.fileSource,'telegram');assert.equal(calls.at(-1),'/files?dialog=person_a&offset=0');
  const parent=runInNewContext((await extract('parentRoute'))+'\nparentRoute',{routeParts:route=>route.split('/'),PARENTS:{files:'settings'}});
  assert.equal(parent('files/dialog/person_a'),'dialogs/person_a');assert.equal(parent('files/file_1'),'files');
});

test('file detail requires explicit recipient, inert preview and exact send confirmation',async()=>{
  const f=fixture(),render=await view('renderFileDetail',f),name='<img src=x onerror=alert(1)>.txt';
  render({revision:71,file:{id:'file_1',name,source:'telegram',size:120,mime_type:'text/plain',status:'stored',can_read:true,can_send:true,text:'<script>not executable</script>'},recipients:[{id:'person_a',name:'Synthetic',username:'example'}]});
  const send=f.nodes.find(node=>node.tag==='button'&&node.children.includes('Проверить отправку'));
  assert.equal(send.disabled,true);await f.click(send);assert.equal(f.actions.length,0);
  const picker=f.nodes.find(node=>node.tag==='input'&&node.attrs.type==='radio'),caption=f.nodes.find(node=>node.tag==='textarea');
  assert.equal(Boolean(picker.attrs.checked),false);assert.equal(send.disabled,true);
  picker.checked=true;picker.listeners.change();caption.value='Проверь этот файл';await f.click(send);
  assert.equal(f.actions.length,1);const [,action,payload,revision,options]=f.actions[0];
  assert.equal(action,'file.send');assert.equal(JSON.stringify(payload),JSON.stringify({id:'file_1',recipient_id:'person_a',caption:'Проверь этот файл'}));assert.equal(revision,71);
  assert.match(options.confirmation[1],/Synthetic \(@example\)/);assert.ok(options.confirmation[1].includes(name));assert.equal(options.confirmation[2],'Подтвердить и отправить');
  assert.equal(f.nodes.some(node=>['img','script','iframe'].includes(node.tag)),false);assert.ok(text(f.root).includes('<script>not executable</script>'));
  await f.click(f.nodes.find(node=>node.tag==='button'&&node.children.includes('Прочитать текст')));
  assert.equal(f.actions[1].action,'file.read');assert.equal(f.actions[1].payload.id,'file_1');
});

test('text-only file never offers original send or read when backend denies it',async()=>{
  const f=fixture(),render=await view('renderFileDetail',f);
  render({revision:2,file:{id:'file_a',name:'Synthetic',source:'telegram',status:'text_only',text:'Только расшифровка',truncated:true,can_read:false,can_send:false},recipients:[]});
  assert.equal(f.nodes.some(node=>node.tag==='card'&&text(node).includes('Отправить человеку')),false);
  assert.equal(f.nodes.some(node=>node.tag==='button'&&node.children.includes('Прочитать текст')),false);
  assert.match(text(f.root),/ограниченная часть/);assert.match(text(f.root),/не будет выдан за исходный файл/);
});

test('file search keeps scope and ignores an older response after a later query',async()=>{
  const f=fixture(),pending=[];f.state.client={get:path=>new Promise(resolve=>pending.push({path,resolve}))};const render=await view('renderFiles',f);
  render({items:[],offset:0,has_more:false,sources:[{id:'telegram',title:'Telegram',status:'ready'},{id:'drive',title:'Личный диск',status:'not_connected'}]},'person_a');
  assert.match(text(f.root),/Не подключён/);
  const search=f.nodes.find(node=>node.tag==='input'&&node.attrs.type==='search');search.value='старое';search.listeners.keydown({key:'Enter',preventDefault(){}});search.value='новое';search.listeners.keydown({key:'Enter',preventDefault(){}});
  assert.equal(pending.length,2);assert.ok(pending.every(item=>item.path.endsWith('&dialog=person_a')));
  pending[1].resolve({items:[{id:'fresh',name:'NEW FILE',source:'telegram',status:'stored',size:1}],offset:0,has_more:false});await new Promise(resolve=>setImmediate(resolve));
  pending[0].resolve({items:[{id:'old',name:'OLD FILE',source:'telegram',status:'stored',size:1}],offset:0,has_more:false});await new Promise(resolve=>setImmediate(resolve));
  assert.match(text(f.root),/NEW FILE/);assert.doesNotMatch(text(f.root),/OLD FILE/);
});

test('file send confirmation cancellation sends no content; lost delivery reply locks repeat',async()=>{
  for(const outcome of ['cancel','sent','unknown','network']){
    const f=fixture();f.state.mutating=0;const calls=[];
    f.state.client={action:async(action,payload,revision)=>{calls.push({action,payload,revision});if(calls.length===1)return {confirmation:{token:'synthetic_confirmation_token'}};if(outcome==='network')throw new Error('connection lost');return {delivery_state:outcome};}};
    const mutate=runInNewContext((await extract('mutate'))+'\nmutate',{...f.context,confirm:async()=>outcome!=='cancel',setConnection(){},loadRoute(){throw new Error('refresh must be explicit');}});
    const source=f.context.button('Send',()=>{}),payload={id:'file_a',recipient_id:'person_a',caption:'Synthetic'};
    await mutate(source,'file.send',payload,9,{refresh:false,confirmation:['Проверить','Synthetic','Отправить'],onResult:()=>{}});
    assert.equal(calls.length,outcome==='cancel'?1:2);assert.equal(source.disabled,outcome!=='cancel');
    if(outcome!=='cancel')assert.equal(calls[1].payload.confirmation_token,'synthetic_confirmation_token');
    if(outcome==='network')assert.equal(f.errors.length,1);
  }
});

test('direct file send locks the first request on lost reply and never starts a second send',async()=>{
  for(const outcome of ['sent','unknown','network']){
    const f=fixture();f.state.mutating=0;const calls=[];
    f.state.client={action:async(action,payload,revision)=>{calls.push({action,payload,revision});if(outcome==='network')throw Error('lost first response');return {delivery_state:outcome};}};
    const mutate=runInNewContext((await extract('mutate'))+'\nmutate',{...f.context,confirm:async()=>{throw Error('non-Drive must not prompt');},setConnection(){},loadRoute(){throw Error('no implicit refresh');}});
    const source=f.context.button('Send',()=>{}),payload={id:'file_a',recipient_id:'person_a'};
    await mutate(source,'file.send',payload,9,{refresh:false,onResult(){}});
    assert.equal(calls.length,1);assert.equal(source.disabled,true);
    await mutate(source,'file.send',payload,9,{refresh:false,onResult(){}});
    assert.equal(calls.length,1);
    if(outcome==='network')assert.equal(f.errors.length,1);
  }
});

test('non-Drive detail exposes immediate send wording and no confirmation modal',async()=>{
  const f=fixture(),render=await view('renderFileDetail',f);
  render({revision:3,file:{id:'file_a',name:'Synthetic.txt',source:'gmail',can_send:true,requires_confirmation:false},recipients:[{id:'person_a',name:'Synthetic'}]});
  const send=f.nodes.find(node=>node.tag==='button'&&node.children.includes('Отправить файл'));
  assert.ok(send);assert.equal(send.disabled,true);assert.match(text(f.root),/сразу передаст/);
  const picker=f.nodes.find(node=>node.tag==='input'&&node.attrs.type==='radio');picker.checked=true;picker.listeners.change();await f.click(send);
  assert.equal(f.actions.length,1);assert.equal(f.actions[0][4].confirmation,undefined);
});

test('file source selection clears dialog scope and Gmail search retains its source',async()=>{
  const f=fixture(),calls=[];f.state.client={get:async path=>{calls.push(path);return {items:[],offset:0,has_more:false,source:'gmail'};}};
  const render=await view('renderFiles',f),sources=[{id:'telegram',title:'Telegram',status:'ready'},{id:'gmail',title:'Gmail',status:'ready'},{id:'drive',title:'Диск',status:'not_connected'}];
  render({items:[],source:'telegram',sources},'person_a');
  await f.click(f.nodes.find(node=>node.tag==='button'&&node.children.includes('Gmail')));
  assert.equal(f.state.fileSource,'gmail');assert.equal(f.state.fileReturn,'files');assert.equal(f.navigated.at(-1),'files');
  const g=fixture();g.state.fileSource='gmail';g.state.client={...f.state.client,action:async(action,payload,revision)=>{assert.equal(action,'file.gmail_search');assert.equal(revision,0);return f.state.client.get('/files?source=gmail&search='+encodeURIComponent(payload.search));}};const gmail=await view('renderFiles',g);
  gmail({items:[],source:'gmail',sources,note:'До 20 вложений; только небольшой размер'});
  const input=g.nodes.find(node=>node.tag==='input'&&node.attrs.type==='search');input.value='счёт';input.listeners.keydown({key:'Enter',preventDefault(){}});await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,1);assert.ok(calls[0].includes('source=gmail'));assert.ok(!calls[0].includes('dialog='));assert.match(text(g.root),/До 20 вложений/);
  assert.equal(g.nodes.some(node=>node.tag==='button'&&node.children.includes('Диск')),false);
});

test('AI analysis requires an explicit question click after local text is available',async()=>{
  const f=fixture(),render=await view('renderFileDetail',f);
  const data={revision:8,file:{id:'file_1',source:'telegram',status:'registered',can_read:true,can_send:true,text:''},recipients:[]};
  render(data);assert.doesNotMatch(text(f.root),/Разобрать с помощником/);assert.equal(f.actions.length,0);
  data.file.text='Synthetic extracted text';data.file.status='extracted';render(data);
  assert.match(text(f.root),/8 000 символов/);assert.match(text(f.root),/Текст прочитан/);
  const run=f.nodes.filter(node=>node.tag==='button'&&node.children.includes('Разобрать с помощником')).at(-1);
  const question=f.nodes.filter(node=>node.tag==='textarea').at(-1);question.value='Какие сроки указаны?';
  await f.click(run);assert.equal(f.actions.length,1);const [,name,payload,revision,options]=f.actions[0];
  assert.equal(name,'file.analyze');assert.equal(JSON.stringify(payload),JSON.stringify({id:'file_1',question:'Какие сроки указаны?'}));assert.equal(revision,8);
  options.onResult({answer:'<script>inert synthetic answer</script>'});assert.ok(text(f.root).includes('<script>inert synthetic answer</script>'));assert.equal(f.nodes.some(node=>node.tag==='script'),false);
  question.value='';await f.click(run);assert.equal(f.actions.length,1);
});

test('public URL card opens only explicit HTTPS file request and navigates to opaque result',async()=>{
  const f=fixture(),render=await view('renderFiles',f);render({items:[],sources:[]});
  assert.match(text(f.root),/сразу отправляет файл выбранному человеку/);assert.match(text(f.root),/Для Google Диска потребуется дополнительное подтверждение/);
  assert.doesNotMatch(text(f.root),/отправляется только после вашего подтверждения/);
  const input=f.nodes.find(node=>node.tag==='input'&&node.attrs.type==='url'),open=f.nodes.find(node=>node.tag==='button'&&node.children.includes('Открыть файл по ссылке'));
  assert.equal(open.disabled,true);assert.equal(f.actions.length,0);assert.match(text(f.root),/поиск по интернету не запускается/);
  for(const url of ['http://example.com/file.txt','https://person:pass@example.com/file.txt','https://example.com/file.txt?token=x','https://example.com/file.txt#fragment','/file.txt','https://example.com:8443/file.txt']){input.value=url;input.listeners.input();assert.equal(open.disabled,true,url);await f.click(open);}
  assert.equal(f.actions.length,0);input.value='https://example.com/file.txt';input.listeners.input();assert.equal(open.disabled,false);await f.click(open);
  const [,action,payload,revision,options]=f.actions[0];assert.equal(action,'file.open_url');assert.equal(payload.url,input.value);assert.equal(revision,0);
  options.onResult({id:'opaque_file_1',message:'File available'});assert.equal(f.navigated.at(-1),'files/opaque_file_1');assert.equal(f.state.dirty,false);
});

test('demo library supports local read, scope and direct non-Drive send without network',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'127.0.0.1',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();
    const scoped=await client.get('/files?dialog=demo_elena');assert.equal(scoped.items.length,2);assert.ok(scoped.sources.some(source=>source.status==='needs_selection'));
    const gmail=await client.get('/files?source=gmail');assert.equal(gmail.items.length,1);assert.equal(gmail.items[0].source,'gmail');assert.equal(scoped.items.every(item=>item.source==='telegram'),true);
    const publicFile=await client.action('file.open_url',{url:'https://example.com/file.txt'},0);assert.match(publicFile.message,/ссылка не открывалась/);assert.equal((await client.get('/files?id='+publicFile.id)).file.source,'public');
    let detail=await client.get('/files?id=demo_asset_text');assert.equal(detail.file.text,'');await client.action('file.read',{id:detail.file.id},detail.revision);
    detail=await client.get('/files?id=demo_asset_text');assert.match(detail.file.text,/Демонстрационный план/);
    const analysis=await client.action('file.analyze',{id:detail.file.id,question:'Какая цель?'},detail.revision);assert.match(analysis.answer,/Sol не вызывался/);detail=await client.get('/files?id=demo_asset_text');
    const payload={id:detail.file.id,recipient_id:'demo_elena',caption:'Synthetic'},sent=await client.action('file.send',payload,detail.revision);
    assert.equal(sent.delivery_state,'sent');assert.equal(sent.confirmation,undefined);assert.match(sent.message,/Реального сообщения.*нет/);
    await assert.rejects(client.action('file.send',payload,detail.revision),error=>error.code==='stale');
  }finally{globalThis.location=previous;}
});

test('demo Drive URL metadata keeps recipient-bound confirmation while ordinary links send directly',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'127.0.0.1',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();
    const protectedUrls=['https://drive.google.com/file/d/synthetic/view','https://docs.google.com/document/d/synthetic/export',
      'https://doc-00.googleusercontent.com/synthetic','https://www.googleapis.com/download/%64rive/v3/files/synthetic'];
    for(const url of protectedUrls){
      const opened=await client.action('file.open_url',{url},0),detail=await client.get('/files?id='+opened.id);
      assert.match(opened.message,/ссылка не открывалась/);assert.equal(detail.file.requires_confirmation,true,url);
      const payload={id:opened.id,recipient_id:'demo_elena',caption:''},first=await client.action('file.send',payload,detail.revision);
      assert.ok(first.confirmation);assert.equal(first.delivery_state,undefined);
      await assert.rejects(client.action('file.send',{...payload,recipient_id:'demo_danil',confirmation_token:first.confirmation.token},detail.revision),error=>error.code==='stale');
      const next=await client.action('file.send',payload,detail.revision);
      const sent=await client.action('file.send',{...payload,confirmation_token:next.confirmation.token},detail.revision);
      assert.equal(sent.delivery_state,'sent');assert.match(sent.message,/Реального сообщения.*нет/);
    }
    const opened=await client.action('file.open_url',{url:'https://drive.google.com.example.org/synthetic.txt'},0);
    const detail=await client.get('/files?id='+opened.id);assert.equal(detail.file.requires_confirmation,false);
    const sent=await client.action('file.send',{id:opened.id,recipient_id:'demo_elena',caption:''},detail.revision);
    assert.equal(sent.delivery_state,'sent');assert.equal(sent.confirmation,undefined);
  }finally{globalThis.location=previous;}
});

test('demo never ignores an old supplied confirmation token after file policy changes',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'127.0.0.1',search:'?demo=1'};
  try{
    const {DemoClient}=await import('./demo.mjs'),client=new DemoClient();
    const opened=await client.action('file.open_url',{url:'https://drive.google.com/file/synthetic'},0);
    const detail=await client.get('/files?id='+opened.id),payload={id:opened.id,recipient_id:'demo_elena',caption:''};
    const first=await client.action('file.send',payload,detail.revision);
    client.libraryFiles.find(file=>file.id===opened.id).requires_confirmation=false;
    await assert.rejects(client.action('file.send',{...payload,recipient_id:'demo_danil',confirmation_token:first.confirmation.token},detail.revision),error=>error.code==='stale');
    await assert.rejects(client.action('file.send',{...payload,confirmation_token:first.confirmation.token},detail.revision),error=>error.code==='stale');
  }finally{globalThis.location=previous;}
});


test('file request review locks exact recipient and attaches review token to explicit send',async()=>{
 const f=fixture(),render=await view('renderFileDetail',f);
 render({revision:3,request:{id:'review_a',recipient_id:'person_a',recipient_name:'Alice',filename:'report.txt'},file:{id:'file_a',name:'report.txt',source:'telegram',can_send:true,requires_confirmation:false},recipients:[{id:'person_b',name:'Bob'}]});
 assert.match(text(f.root),/Получатель запроса: Alice/);
 const send=f.nodes.find(node=>node.tag==='button'&&node.children.includes('Отправить файл'));
 assert.equal(send.disabled,false);await f.click(send);
 assert.equal(f.actions[0][2].recipient_id,'person_a');assert.equal(f.actions[0][2].review_id,'review_a');
});

test('file request cards preserve filename and scoped request while navigating',async()=>{
 const f=fixture(),render=await view('renderFiles',f);
 render({items:[],requests:[{id:'review_a',filename:'Отчёт.txt',recipient_id:'person_a',recipient_name:'Alice'}]});
 assert.match(text(f.root),/Запросы на файл/);
 await f.click(f.nodes.find(node=>node.tag==='button'&&node.children.includes('Выбрать файл для отправки')));
 assert.equal(f.state.fileRequest.id,'review_a');assert.equal(f.navigated.at(-1),'files');
});
