import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {runInNewContext} from 'node:vm';
import {Client,ApiError,assertRelativePath,formatDate,initials,isDemoLocation,requestId,safeMessage,timeLeft,normalizedRoute,createHomeScreenController,homeScreenCopy,THEME_KEY,themePreference,readThemePreference,saveThemePreference,effectiveTheme,canResumeRefresh,freshnessLabel,overviewCount,proposedDurationNotice} from './api.mjs';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import './test_files.mjs';
import './test_contacts.mjs';
import './test_exports.mjs';
import './test_search.mjs';
import './test_assistant.mjs';
import {boundedResponseText} from './api.mjs';

test('C-11 response limit counts UTF-8 bytes and cancels an oversized stream',async()=>{
  const text='Ж'.repeat(300000);
  await assert.rejects(()=>boundedResponseText({text:async()=>text}),/invalid_response|Не удалось|Сервис/);
  let cancelled=false;
  const bytes=new TextEncoder().encode(text);
  const stream=new ReadableStream({start(controller){controller.enqueue(bytes);},cancel(){cancelled=true;}});
  await assert.rejects(()=>boundedResponseText({body:stream}));assert.equal(cancelled,true);
  assert.equal(await boundedResponseText(new Response('Привет')),'Привет');
});

test('every shipped JavaScript file parses before UI scenarios',()=>{
  for(const file of ['app.mjs','api.mjs','voice.mjs','demo.mjs','personalization.mjs','timing.mjs','contacts.mjs','exports.mjs','assistant.mjs']){
    const result=spawnSync(process.execPath,['--check',fileURLToPath(new URL(file,import.meta.url))],{encoding:'utf8'});
    assert.equal(result.status,0,result.stderr);
  }
});

// Resolve the root palette in source order and by selector specificity. This
// catches a later :root light palette partially overwriting Telegram dark mode.
function rootPalette(css,theme){
  const values=new Map();
  for(const [,selectorText,body]of css.replace(/\/\*[\s\S]*?\*\//g,'').matchAll(/([^{}]+)\{([^{}]*)\}/g)){
    for(const raw of selectorText.split(',')){
      const selector=raw.trim();
      if(!/^(?::root)?(?:\[data-theme=(?:light|dark)\])?$/.test(selector)||!selector)continue;
      const selectedTheme=/\[data-theme=(light|dark)\]/.exec(selector)?.[1];
      if(selectedTheme&&selectedTheme!==theme)continue;
      const specificity=Number(selector.includes(':root'))+Number(Boolean(selectedTheme));
      for(const [,name,value]of body.matchAll(/(--[\w-]+)\s*:\s*([^;{}]+)/g)){
        if(specificity>=(values.get(name)?.specificity??-1))values.set(name,{specificity,value:value.trim()});
      }
    }
  }
  return Object.fromEntries([...values].map(([name,entry])=>[name,entry.value]));
}
function luminance(hex){
  assert.match(hex,/^#[a-f\d]{3}(?:[a-f\d]{3})?$/i);
  const full=hex.length===4?hex.slice(1).split('').map(value=>value+value).join(''):hex.slice(1);
  const [r,g,b]=full.match(/../g).map(value=>parseInt(value,16)/255).map(value=>value<=.04045?value/12.92:((value+.055)/1.055)**2.4);
  return .2126*r+.7152*g+.0722*b;
}
function contrast(a,b){const first=luminance(a),second=luminance(b);return (Math.max(first,second)+.05)/(Math.min(first,second)+.05);}
test('disabled button cascade preserves readable contrast and a distinct noninteractive state',async()=>{
  const css=await readFile(new URL('./style.css',import.meta.url),'utf8');
  const declarations=selector=>Object.fromEntries([...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].filter(([,selectors])=>selectors.split(',').some(value=>value.trim()===selector)).flatMap(([,_,body])=>[...body.matchAll(/([\w-]+)\s*:\s*([^;{}]+)/g)].map(([,key,value])=>[key,value.trim()])));
  const disabled={...declarations('button:disabled'),...declarations('.button:disabled')};
  assert.equal(Number(disabled.opacity),1);assert.equal(disabled.cursor,'not-allowed');assert.equal(disabled['border-style'],'dashed');assert.equal(declarations('.button:disabled:hover').filter,'none');
  for(const theme of ['light','dark']){
    const palette=rootPalette(css,theme),resolve=value=>value==='white'?'#ffffff':value.replace(/var\((--[\w-]+)\)/g,(_,key)=>palette[key]);
    for(const variant of ['','.secondary','.quiet','.danger','.green']){
      const style={...declarations('.button'),...(variant?declarations('.button'+variant):{}),...disabled};
      if(theme==='dark'&&!variant)Object.assign(style,declarations('[data-theme=dark] .button:not(.secondary):not(.quiet):not(.danger):not(.green):not([aria-pressed])'));
      assert.ok(contrast(resolve(style.color),resolve(style.background))>=4.5,`${theme} disabled ${variant||'primary'} text`);
    }
  }
});

test('settings use current owner-wait intervals without inventing missing values',async()=>{
  const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8');
  const fn=source.slice(source.indexOf('function replyTimingRows('),source.indexOf('function renderSettings('));
  const get=runInNewContext(fn+';replyTimingRows');
  const modern=get({wait_for_owner:true,stealth_only:true,global_stealth:false,normal_wait_seconds:300,stealth_wait_seconds:120,normal_owner_pause_seconds:30,stealth_owner_pause_seconds:0,owner_pause_seconds:900,reply_delay_seconds:6});
  assert.deepEqual(Array.from(modern,row=>row[1]),['2 мин','Без ожидания','6 сек']);assert.match(modern[0][2],/первого сообщения/);assert.doesNotMatch(modern.flat().join(' '),/15 мин|Обычный|обычный/);
  assert.match(modern[1][2],/не сохраняет и не обрабатывает/);assert.match(modern[1][2],/Ноль снимает паузу, но не возвращает пропущенные сообщения/);
  assert.match(modern[1][2],/После её окончания ждёт новое сообщение/);assert.doesNotMatch(modern.flat().join(' '),/входящие ждут окончания/);
  assert.deepEqual(Array.from(get({wait_for_owner:true}),row=>row[1]),Array(3).fill('Не получено'));
  assert.deepEqual(Array.from(get({wait_for_owner:false,owner_pause_seconds:900,reply_delay_seconds:6}),row=>row[1]),['15 мин','6 сек']);
});

test('confirmed sent action stays locked even if rendering fails and replay never sends twice',async()=>{
  const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8');
  const fn=source.slice(source.indexOf('async function mutate('),source.indexOf('function actionButton('));
  for(const confirmedReplay of [false,true]){
    let calls=0,errors=0;const state={generation:1,authenticated:true,mutating:0,client:{action:async()=>{calls++;return !confirmedReplay&&calls===1?{confirmation:{token:'a'.repeat(20)}}:{delivery_state:'sent',warning:'sent_bookkeeping_incomplete'};}}};
    const button={disabled:false,textContent:'Отправить',setAttribute(){},removeAttribute(){},closest(){return null;}};
    const mutate=runInNewContext(fn+';mutate',{state,current:()=>true,ApiError,confirm:async()=>true,setConnection(){},freshnessLabel:()=>'',toast(){},requestError(){errors++;},root:{}});
    await mutate(button,'draft.send',{id:'opaque'},1,{confirmation:['Проверка'],onResult(){throw Error('render failed');}});
    assert.equal(button.disabled,true);assert.equal(button.textContent,'Отправлено');assert.equal(errors,1);const count=calls;
    await mutate(button,'draft.send',{id:'opaque'},1,{});assert.equal(calls,count);assert.equal(calls,confirmedReplay?1:2);
  }
});

test('reviewed draft approval exchanges token in one gesture and locks concurrent or repeated clicks',async()=>{
  const calls=[];let resolvePreview;
  const state={generation:1,authenticated:true,mutating:0,client:{action:async(action,payload,revision)=>{calls.push({action,payload,revision});if(calls.length===1)return await new Promise(resolve=>{resolvePreview=resolve;});return {delivery_state:'sent'};}}};
  const source={disabled:false,textContent:'Одобрить и отправить',setAttribute(){},removeAttribute(){},closest(){return null;}};
  const mutate=runInNewContext((await extractFunction('mutate'))+';mutate',{state,current:()=>true,ApiError,confirm:async()=>{throw Error('extra modal');},setConnection(){},freshnessLabel:()=>'',toast(){},requestError:error=>{throw error;},root:{}});
  const first=mutate(source,'draft.send',{id:'exact_draft'},87,{reviewedDraft:true,reviewStillCurrent:()=>true,refresh:false});
  await mutate(source,'draft.send',{id:'exact_draft'},87,{reviewedDraft:true});assert.equal(calls.length,1);
  resolvePreview({confirmation:{token:'synthetic_token_123456'}});await first;
  assert.equal(calls.length,2);assert.equal(calls[1].payload.id,'exact_draft');assert.equal(calls[1].payload.confirmation_token,'synthetic_token_123456');assert.equal(calls[1].revision,87);assert.equal(source.disabled,true);assert.equal(source.textContent,'Отправлено');
  await mutate(source,'draft.send',{id:'exact_draft'},87,{reviewedDraft:true});assert.equal(calls.length,2);
});

test('shared draft action lock prevents concurrent queue rows or feedback resurrecting a sent response',async()=>{
  let finish;const calls=[],renders=[],toasts=[];
  const state={generation:1,authenticated:true,mutating:0,client:{action:async(action,payload)=>{calls.push({action,payload});return await new Promise(resolve=>{finish=resolve;});}}};
  const control=()=>({disabled:false,textContent:'Согласовать',setAttribute(){},removeAttribute(){},closest(){return null;}}),first=control(),other=control();
  const mutate=runInNewContext((await extractFunction('mutate'))+';mutate',{state,current:()=>true,ApiError,toast:value=>toasts.push(value),setConnection(){},freshnessLabel:()=>'',requestError:error=>{throw error;},root:{}});
  const sending=mutate(first,'draft.send',{id:'draft_a'},1,{reviewedDraft:true,refresh:false,onResult:()=>renders.push(['draft_b'])});
  await mutate(other,'draft.send',{id:'draft_b'},2,{reviewedDraft:true,refresh:false,onResult:()=>renders.push(['draft_a'])});
  for(const action of ['draft.feedback','draft.edit','draft.reject'])await mutate(other,action,{id:'draft_a'},1,{refresh:false,onResult:()=>renders.push(['stale'])});
  assert.equal(calls.length,1);assert.equal(toasts.length,4);assert.equal(other.disabled,false);
  finish({delivery_state:'sent'});await sending;assert.deepEqual(renders,[['draft_b']]);assert.equal(state.mutating,0);
});

test('reviewed-draft convenience never bypasses special source acknowledgement or other action confirmation',async()=>{
  for(const [action,payload]of [['draft.send',{id:'draft',acknowledge_unverified_source:true}],['file.send',{id:'file'}],['calendar.confirm',{id:'event'}]]){
    let calls=0,modals=0;const state={generation:1,authenticated:true,mutating:0,client:{action:async()=>{calls++;return {confirmation:{token:'synthetic_token_123456'}};}}};
    const source={disabled:false,textContent:'Отправить',setAttribute(){},removeAttribute(){},closest(){return null;}};
    const mutate=runInNewContext((await extractFunction('mutate'))+';mutate',{state,current:()=>true,ApiError,confirm:async()=>{modals++;return false;},requestError:error=>{throw error;},root:{}});
    await mutate(source,action,payload,1,{reviewedDraft:true,refresh:false});assert.equal(calls,1);assert.equal(modals,1);assert.equal(source.disabled,false);
  }
});

test('draft lost reply never retries or claims success; changed preview never consumes token',async()=>{
  for(const scenario of ['first_lost','send_lost','changed_preview','navigated']){
    let calls=0,stillCurrent=true;const errors=[];
    const state={generation:1,authenticated:true,mutating:0,client:{action:async()=>{calls++;if(scenario==='first_lost'||calls===2)throw new ApiError('network','offline');if(scenario==='navigated')stillCurrent=false;return {confirmation:{token:'synthetic_token_123456'}};}}};
    const source={disabled:false,textContent:'Одобрить',setAttribute(){},removeAttribute(){},closest(){return null;}};
    const mutate=runInNewContext((await extractFunction('mutate'))+';mutate',{state,current:()=>stillCurrent,ApiError,confirm:async()=>{throw Error('unexpected modal');},requestError:error=>errors.push(error),root:{}});
    await mutate(source,'draft.send',{id:'saved_draft'},9,{reviewedDraft:true,reviewStillCurrent:()=>scenario!=='changed_preview',refresh:false});
    assert.equal(calls,scenario==='send_lost'?2:1);assert.notEqual(source.textContent,'Отправлено');
    if(scenario.endsWith('lost')){assert.equal(source.disabled,true);await mutate(source,'draft.send',{id:'saved_draft'},9,{reviewedDraft:true});assert.equal(calls,scenario==='send_lost'?2:1);}
    if(scenario==='changed_preview')assert.equal(errors[0].code,'draft_context_changed');
  }
});

test('draft queue resume is fresh while detail edits and paused forms are preserved',()=>{
  const state={authenticated:true,route:'drafts',dirty:false,loading:false,mutating:0,modalOpen:false,editing:false,voice:false};
  assert.equal(canResumeRefresh(state,31000),true);assert.equal(canResumeRefresh({...state,route:'drafts/opaque'},31000),false);assert.equal(canResumeRefresh({...state,dirty:true},31000),false);
  for(const code of ['draft_expired','draft_context_changed','draft_revoked','draft_paused','draft_connection_unavailable','draft_uncertain','draft_already_sent','draft_document_unverified'])assert.doesNotMatch(safeMessage(new ApiError(code,'PRIVATE_BODY')),/PRIVATE_BODY/);
});

test('definitive draft rejection stays locked with refresh wording distinct from uncertain delivery',async()=>{
  for(const code of ['draft_paused','draft_context_changed','draft_expired','draft_revoked','draft_rejected','draft_connection_unavailable','draft_document_unverified','draft_confirmation_expired','network','draft_uncertain'])for(const afterToken of [false,true]){
    let calls=0;const state={generation:1,authenticated:true,mutating:0,client:{action:async()=>{calls++;if(afterToken&&calls===1)return {confirmation:{token:'synthetic_token_123456'}};throw new ApiError(code,'fixture');}}};
    const source={disabled:false,textContent:'Одобрить',setAttribute(){},removeAttribute(){},closest(){return null;}};
    const mutate=runInNewContext((await extractFunction('mutate'))+';mutate',{state,current:()=>true,ApiError,requestError(){},root:{}});
    await mutate(source,'draft.send',{id:'exact_draft'},1,{reviewedDraft:true,refresh:false});
    assert.equal(source.disabled,true);assert.equal(source.textContent,['network','draft_uncertain'].includes(code)?'Проверьте статус доставки':'Обновите ответ');
    await mutate(source,'draft.send',{id:'exact_draft'},1,{reviewedDraft:true});assert.equal(calls,afterToken?2:1);
  }
});

test('draft page navigation ignores old responses and makes no request with unsaved edits',async()=>{
  const pending=[],rendered=[],state={generation:2,route:'drafts',dirty:false,mutating:0,client:{get:path=>new Promise(resolve=>pending.push({path,resolve}))}};
  const load=runInNewContext((await extractFunction('loadDraftPage'))+';loadDraftPage',{state,current:gen=>state.generation===gen,personalViews:()=>({renderDrafts:data=>rendered.push(data)}),requestError:error=>{throw error;}});
  const old=load(50),recent=load(100);pending[1].resolve({items:[],offset:100});await recent;pending[0].resolve({items:[],offset:50});await old;assert.equal(rendered.length,1);assert.equal(rendered[0].offset,100);
  state.dirty=true;await load(0);assert.equal(pending.length,2);assert.equal(state.draftOffset,100);
});
for(const theme of ['light','dark'])test(`Telegram ${theme} palette keeps readable page, cards and controls after all CSS overrides`,async()=>{
  const palette=rootPalette(await readFile(new URL('./style.css',import.meta.url),'utf8'),theme);
  assert.ok(theme==='dark'?luminance(palette['--bg'])<.1:luminance(palette['--bg'])>.8,'Page theme must match the Telegram theme');
  for(const background of ['--bg','--panel','--panel-alt','--blue-soft','--green-soft']){
    assert.ok(contrast(palette['--ink'],palette[background])>=4.5,`Unreadable ${theme} main text on ${background}`);
    assert.ok(contrast(palette['--muted'],palette[background])>=4.5,`Unreadable ${theme} secondary text on ${background}`);
  }
  for(const [foreground,background]of [['--blue','--blue-soft'],['--green','--green-soft'],['--red','--red-soft'],['--amber','--amber-soft']])assert.ok(contrast(palette[foreground],palette[background])>=4.5,`${theme} accent text needs readable contrast`);
  assert.ok(contrast(palette['--panel'],palette['--blue'])>=4.5,`${theme} selected switch text needs readable contrast`);
  for(const background of ['--bg','--panel','--panel-alt'])assert.ok(contrast(palette['--control-line'],palette[background])>=3,`${theme} control boundary needs visible contrast`);
});

test('theme defaults to Telegram, has explicit overrides and only stores the appearance enum',()=>{
  const entries=new Map(),writes=[];const storage={getItem:key=>entries.get(key),setItem:(key,value)=>{writes.push([key,value]);entries.set(key,value);},removeItem:key=>entries.delete(key)};
  assert.equal(readThemePreference(storage),'system');assert.equal(effectiveTheme('system','dark',false),'dark');assert.equal(effectiveTheme('system','light',true),'light');assert.equal(effectiveTheme('system',undefined,true),'dark');
  assert.equal(effectiveTheme('light','dark',true),'light');assert.equal(effectiveTheme('dark','light',false),'dark');
  saveThemePreference(storage,'dark');assert.equal(readThemePreference(storage),'dark');saveThemePreference(storage,'light');assert.deepEqual(writes,[[THEME_KEY,'dark'],[THEME_KEY,'light']]);
  for(const value of [null,undefined,'private message',{token:'secret'},'DARK']){assert.equal(themePreference(value),'system');saveThemePreference(storage,value);assert.equal(entries.size,0);}
  assert.equal(writes.length,2);const denied={getItem(){throw Error('blocked');},setItem(){throw Error('blocked');}};assert.equal(readThemePreference(denied),'system');assert.equal(saveThemePreference(denied,'dark'),false);
});
test('resume refresh reads safe screens after a pause and preserves forms, recordings and actions',()=>{
  const safe={authenticated:true,route:'calendar',dirty:false,loading:false,mutating:0,modalOpen:false,editing:false,voice:false};
  assert.equal(canResumeRefresh(safe,30000),true);assert.equal(canResumeRefresh(safe,29999),false);
  for(const key of ['dirty','loading','mutating','modalOpen','editing','voice'])assert.equal(canResumeRefresh({...safe,[key]:true},60000),false,key);
  assert.equal(canResumeRefresh({...safe,authenticated:false},60000),false);
  for(const route of ['calendar/new','calendar/event','context/personal','privacy/person','archives','ask','settings','summaries'])assert.equal(canResumeRefresh({...safe,route},60000),false,route);
});
test('freshness labels never mistake demo, unloaded or loading data for a fresh live response',()=>{
  assert.match(freshnessLabel({demo:true,loadedAt:12345678}),/Демо.*вымышленные/);assert.equal(freshnessLabel({loadedAt:0}),'Ещё не загружено');assert.equal(freshnessLabel({loadedAt:123,loading:true}),'Обновляем…');assert.match(freshnessLabel({loadedAt:12345678}),/^Получено \d\d:\d\d:\d\d$/);
});
test('overview counts distinguish unloaded, page size, partial results and explicit totals',()=>{
  assert.equal(overviewCount({},'mail').value,'Не загружено');assert.equal(overviewCount({mail:[]},'mail').value,'Не загружено');
  assert.deepEqual(overviewCount({counts:{mail:20}},'mail'),{value:'20',hint:'Последние письма'});
  assert.deepEqual(overviewCount({counts:{events:0}},'events'),{value:'0',hint:'Сегодня · Москва'});
  assert.deepEqual(overviewCount({counts:{dialogs:20},counts_meta:{dialogs:{limited:true}}},'dialogs'),{value:'20+',hint:'В видимом списке'});
  assert.deepEqual(overviewCount({counts:{dialogs:21},counts_meta:{dialogs:{scope:'total'}}},'dialogs'),{value:'21',hint:'Всего'});
});
test('routes accept known resources and reject malformed encoding without throwing',()=>{
  for(const route of ['privacy','privacy/opaque_123','storage','archives','summaries/report_2','calendar/new','personalization','personalization/opaque_123','drafts/opaque_123'])assert.equal(normalizedRoute(route),route);
  for(const route of ['dialogs/%ZZ','dialogs/%E0%A4','https://other','../mail','mail//x','unknown','mail/x?y',null])assert.equal(normalizedRoute(route),'overview');
});
test('home-screen install requires a real supported Telegram result and never fabricates success',()=>{
  let check,added,removed,adds=0;const states=[];
  const telegram={isVersionAtLeast:()=>true,checkHomeScreenStatus:callback=>{check=callback;},addToHomeScreen:()=>{adds++;},onEvent:(name,callback)=>{assert.equal(name,'homeScreenAdded');added=callback;},offEvent:(_name,callback)=>{removed=callback;}};
  const controller=createHomeScreenController(telegram,status=>states.push(status));controller.check();assert.equal(controller.status,'checking');assert.equal(controller.add(),false);
  check('missed');assert.equal(homeScreenCopy(controller.status).canAdd,true);controller.add();assert.equal(adds,1);assert.equal(controller.status,'requested');assert.match(homeScreenCopy(controller.status).text,/не подтверждена/);
  added();assert.equal(controller.status,'added');assert.equal(controller.add(),false);controller.dispose();assert.equal(removed,added);added();assert.equal(controller.status,'added');
});
test('unsupported, unknown, timed out and late home-screen callbacks remain distinct',async()=>{
  const unsupported=createHomeScreenController(null);unsupported.check();assert.equal(unsupported.status,'unsupported');assert.equal(unsupported.add(),false);unsupported.dispose();
  const callbacks=[];const telegram={isVersionAtLeast:()=>true,checkHomeScreenStatus:callback=>callbacks.push(callback),addToHomeScreen:()=>{}};
  const controller=createHomeScreenController(telegram,()=>{},{timeout:2});controller.check();await new Promise(resolve=>setTimeout(resolve,10));assert.equal(controller.status,'unavailable');
  controller.check();callbacks[0]('added');assert.equal(controller.status,'checking');callbacks[1]('unknown');assert.equal(controller.status,'unknown');assert.equal(homeScreenCopy(controller.status).canAdd,true);
  controller.dispose();callbacks[1]('added');assert.equal(controller.status,'unknown');
});
async function extractFunction(name){
  const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8');const needle=(source.includes('async function '+name+'(')?'async ':'')+'function '+name+'(';const start=source.indexOf(needle);assert.ok(start>=0,name);
  const following=source.slice(start+needle.length);const match=/\n(?:async )?function |\n\$\('back'\)/.exec(following);assert.ok(match,name);return source.slice(start,start+needle.length+match.index);
}
test('Claude budget distinguishes monthly spend, pending holds and reserve without claiming account credit',async()=>{
  const render=runInNewContext((await extractFunction('claudeBudgetCard'))+';claudeBudgetCard',{
    el:(_tag,_attrs,...children)=>children.flat(Infinity).filter(Boolean).join(' '),
    card:(title,_icon,children)=>title+' '+children.flat(Infinity).filter(Boolean).join(' '),notice:text=>text});
  const value={base_usd:120,limit_usd:140,spent_usd:119,reserved_usd:3,remaining_usd:18,reserve_in_use:true,unresolved_calls:1,period:'2026-10',hard_limit:true};
  const output=render(value);
  for(const text of ['$120.00 + резерв $20.00','$140.00','2026-10 · календарный месяц UTC','Учтённый расход $119.00','Удержано для запросов $3.00','Доступно с учётом удержаний $18.00','используется резерв','не остаток кредита'])assert.ok(output.includes(text),text);
  assert.doesNotMatch(render({...value,spent_usd:1,reserved_usd:0,remaining_usd:139,reserve_in_use:false,unresolved_calls:0}),/используется резерв/);
  assert.match(render({...value,remaining_usd:0}),/Новые запросы Claude остановлены/);
});

test('absent Claude data stays absent; unavailable or malformed budget never invents zero balance',async()=>{
  const render=runInNewContext((await extractFunction('claudeBudgetCard'))+';claudeBudgetCard',{
    el:(_tag,_attrs,...children)=>children.flat(Infinity).join(' '),card:(title,_icon,children)=>title+' '+children,notice:text=>text});
  assert.equal(render(undefined),null);
  const withoutCap=render({hard_limit:false,remaining_usd:null,spent_usd:12.34,reserved_usd:0,period:'2026-11',unresolved_calls:0});
  assert.match(withoutCap,/12\.34/);assert.match(withoutCap,/лимит.*выключен/);assert.doesNotMatch(withoutCap,/Остаток неизвестен/);
  for(const data of [{unavailable:true,hard_limit:true},{available:false},{base_usd:120,limit_usd:140,spent_usd:-1,reserved_usd:0,remaining_usd:140,reserve_in_use:false,unresolved_calls:0,period:'2026-10',hard_limit:true}]){
    const output=render(data);assert.match(output,/Остаток неизвестен/);assert.doesNotMatch(output,/\$0/);
  }
  const settings=await extractFunction('renderSettings');
  assert.match(settings,/OpenAI: оценка расходов/);assert.match(settings,/только OpenAI/);assert.match(settings,/вызовов всех провайдеров/);
  for(const code of ['claude_budget','claude_accounting'])assert.doesNotMatch(safeMessage(new ApiError(code,'PRIVATE_PROVIDER_DATA')),/PRIVATE_PROVIDER_DATA/);
});

test('theme override updates the visible app and Telegram frame without changing Telegram preference',async()=>{
  const state={theme:'dark',demo:false},calls=[],telegram={colorScheme:'light',isVersionAtLeast:()=>true,setHeaderColor:value=>calls.push(value),setBackgroundColor:value=>calls.push(value)};
  const document={documentElement:{dataset:{},style:{setProperty(){}}},querySelector:()=>({setAttribute(){}})};
  const apply=runInNewContext((await extractFunction('updateTelegramTheme'))+'\nupdateTelegramTheme',{state,telegram,document,effectiveTheme,systemAppearance:{matches:false}});
  apply();assert.equal(document.documentElement.dataset.theme,'dark');assert.deepEqual(calls,['#10231a','#10231a']);assert.equal(telegram.colorScheme,'light');
  state.theme='system';apply();assert.equal(document.documentElement.dataset.theme,'light');assert.equal(calls.at(-1),'#f3f7f4');
});
test('returning to a safe screen refreshes once and never refreshes a dirty or unauthenticated screen',async()=>{
  let now=1000;const state={authenticated:true,route:'calendar',hiddenAt:0,loading:false,dirty:false},document={hidden:true,activeElement:{tagName:'DIV'}},loads=[],labels=[];
  const resume=runInNewContext((await extractFunction('resumeAfterPause'))+'\nresumeAfterPause',{state,document,Date:{now:()=>now},voiceInput:null,$:()=>({open:false}),canResumeRefresh,loadRoute:async route=>loads.push(route),setConnection:(_kind,label)=>labels.push(label)});
  await resume();now=32000;document.hidden=false;await resume();await resume();assert.deepEqual(loads,['calendar']);
  state.hiddenAt=1000;state.dirty=true;await resume();assert.equal(loads.length,1);assert.match(labels.at(-1),/Данные до паузы/);
  state.authenticated=false;state.dirty=false;state.hiddenAt=1000;await resume();assert.equal(loads.length,1);
});
test('a failed initial authentication can be retried by starting a fresh connection',async()=>{
  const state={starting:false,generation:0,authenticated:false},nodes=new Map();let calls=0,errors=0,routes=0,ready=0;
  class FixtureClient{dispose(){}async authenticate(){calls++;if(calls===1)throw new ApiError('network','offline');}async get(){return {owner:{name:'Fixture'}};}}
  const telegram={initData:'synthetic',ready:()=>{ready++;},expand(){},isVersionAtLeast:()=>false,onEvent(){}};
  const start=runInNewContext((await extractFunction('start'))+'\nstart',{state,Client:FixtureClient,ApiError,telegram,telegramBound:false,Telegram:{WebApp:telegram},$:id=>{if(!nodes.has(id))nodes.set(id,{});return nodes.get(id);},clearContactState(){},disposeVoice(){},disposeHome(){},loadingStart(){},location:{hash:''},isDemoLocation:()=>false,updateTelegramTheme(){},startupError:()=>{errors++;},loadRoute:async()=>{routes++;},setTimeout});
  await start();assert.equal(errors,1);assert.equal(state.authenticated,false);assert.equal(state.starting,false);assert.equal(routes,0);
  await start();assert.equal(calls,2);assert.equal(state.authenticated,true);assert.equal(routes,1);assert.equal(ready,2);
});
test('late response from previous navigation never renders after opening a new screen',async()=>{
  const pending=[],renders=[],state={authenticated:true,generation:0,client:{get:path=>new Promise(resolve=>pending.push({path,resolve}))}};
  const no=()=>{};const node={setAttribute:no,focus:no};
  const load=runInNewContext((await extractFunction('loadRoute'))+'\nloadRoute',{state,AbortController,normalizedRoute,freshnessLabel,disposeVoice:no,disposeHome:no,renderNavigation:no,root:node,replace:no,el:no,routeParts:route=>route.split('/'),current:gen=>state.generation===gen&&state.authenticated,renderDialogs:data=>renders.push(data.key),renderMail:data=>renders.push(data.key),setConnection:no,$:()=>({}),window:{scrollTo:no},requestError:no,intro:no});
  const older=load('dialogs'),newer=load('mail');assert.equal(pending.length,2);pending[1].resolve({key:'mail'});await newer;pending[0].resolve({key:'old-dialogs'});await older;assert.deepEqual(renders,['mail']);
});
test('back navigation returns from details to section and then overview',async()=>{
  const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8');const parents=source.match(/^const PARENTS = .*;$/m)[0];
  const parent=runInNewContext(parents+'\n'+await extractFunction('parentRoute')+'\nparentRoute',{routeParts:value=>value.split('/')});
  assert.equal(parent('privacy/person'),'privacy');assert.equal(parent('privacy'),'settings');assert.equal(parent('storage'),'settings');assert.equal(parent('settings'),'overview');assert.equal(parent('context/personal'),'settings');assert.equal(parent('archives'),'contacts');assert.equal(parent('dialogs/person'),'dialogs');assert.equal(parent('dialogs'),'contacts');assert.equal(parent('contacts'),'overview');assert.equal(parent('files'),'overview');assert.equal(parent('search'),'files');assert.equal(parent('desk'),'overview');assert.equal(parent('mail'),'desk');
});
test('calendar opens today explicitly, week tab stays a list, and event ids keep the detail endpoint',async()=>{
  const calls=[],rendered=[],state={authenticated:true,generation:0,client:{get:async path=>{calls.push(path);return {view:path.endsWith('week')?'week':'today',events:[]};}}};
  const no=()=>{};const node={setAttribute:no,focus:no};
  const load=runInNewContext((await extractFunction('loadRoute'))+'\nloadRoute',{state,AbortController,normalizedRoute,freshnessLabel,disposeVoice:no,disposeHome:no,renderNavigation:no,root:node,replace:no,el:no,routeParts:route=>route.split('/'),current:gen=>state.generation===gen&&state.authenticated,renderCalendar:data=>rendered.push(data.view),renderCalendarEvent:(_data,id)=>rendered.push(id),renderCalendarNew:()=>rendered.push('new'),setConnection:no,$:()=>({}),window:{scrollTo:no},requestError:error=>{throw error;},intro:no});
  await load('calendar');await load('calendar/week');await load('calendar/event_123');await load('calendar/new');
  assert.deepEqual(calls,['/calendar?view=today','/calendar?view=week','/calendar?id=event_123','/calendar?view=today']);
  assert.deepEqual(rendered,['today','week','event_123','new']);
});

test('desk loads independent confirmed stealth data and tolerates only its unavailable screen',async()=>{
  const calls=[],rendered=[],state={authenticated:true,generation:0,client:{get:async path=>{calls.push(path);if(path==='/personalization')throw new ApiError('unavailable','test');return {owner:{name:'Fixture'}};}}};
  const no=()=>{},node={setAttribute:no,focus:no};
  const load=runInNewContext((await extractFunction('loadRoute'))+'\nloadRoute',{state,AbortController,normalizedRoute,freshnessLabel,disposeVoice:no,disposeHome:no,renderNavigation:no,root:node,replace:no,el:no,routeParts:route=>route.split('/'),current:gen=>state.generation===gen&&state.authenticated,hydrateOverview:async()=>{},renderOverview:(data,personal)=>rendered.push([data,personal]),setConnection:no,$:()=>({}),window:{scrollTo:no},requestError:error=>{throw error;},intro:no});
  await load('desk');assert.deepEqual(calls,['/bootstrap','/personalization']);assert.equal(rendered[0][0].owner.name,'Fixture');assert.equal(rendered[0][1].available,false);
});
test('overview hero reports both master switches, preserves pause authority and never enables timing',async()=>{
  let tree;const shape=(tag,attrs={},...children)=>({tag,attrs,children});
  const read=runInNewContext((await extractFunction('overviewReplyState'))+'\noverviewReplyState');
  const render=runInNewContext((await extractFunction('renderOverview'))+'\nrenderOverview',{
    overviewReplyState:read,overviewEmpty:()=>null,available:()=>true,el:shape,actionButton:(label,action,payload,revision)=>({type:'action',label,action,payload,revision}),linkButton:(label,route)=>({type:'link',label,route}),replace:(_root,...nodes)=>{tree=nodes;},root:{append(){}},intro:shape,personalViews:()=>({overviewStealthCard:()=>null,overviewApprovalCard:()=>null}),overviewCount,rows:()=>[],card:shape,list:()=>null,eventRow:shape,mailRow:shape,dialogRow:shape,empty:shape,textLink:shape,quick:shape,homeScreenCard:()=>null,state:{bootstrap:{capabilities:{}}}});
  for(const emergency of [true,false,undefined])for(const master of [true,false,undefined]){
    const personal={available:true,ready:true,global:{timing_auto_enabled:master}},status={enabled:emergency},view=read(status,personal);render({status,revision:42},personal);
    const hero=tree[1],control=hero.children[1],label=hero.children[0].children[0].children[0];
    assert.equal(view.active,emergency===true&&master===true,`${emergency}/${master}`);assert.equal(label,view.label);
    if(emergency===undefined){assert.equal(control.type,'link');assert.equal(control.route,'status');assert.doesNotMatch(label,/включены/);}
    else if(emergency===true&&master===false){assert.equal(label,'Автоответы выключены');assert.equal(control.type,'link');assert.equal(control.route,'timing');assert.equal(control.label,'Открыть скорость ответов');}
    else{assert.equal(control.type,'action');assert.equal(control.action,'secretary.set_enabled');assert.equal(control.revision,42);assert.deepEqual(Object.keys(control.payload),['enabled']);assert.equal(control.payload.enabled,!emergency);assert.equal(control.label,emergency?'Приостановить':'Снять общую паузу');}
    if(emergency===false&&master===false)assert.match(view.description,/само по себе не включит автоответы/);
    if(emergency===true&&master===undefined)assert.match(label,/не проверена/);
  }
  for(const personal of [null,{}, {available:false,ready:true,global:{timing_auto_enabled:true}},{available:true,ready:false,global:{timing_auto_enabled:true}}])assert.equal(read({enabled:true},personal).active,false);
});
test('saving timing then returning home rereads confirmed status without browser or bootstrap cache',async()=>{
  const previous=globalThis.fetch,calls=[],states=[];let master=true;
  globalThis.fetch=async(url,options)=>{
    calls.push({url,options});let data={revision:9};
    if(url==='/api/v1/actions'){const body=JSON.parse(options.body);assert.equal(body.action,'timing.configure');assert.deepEqual(body.payload,{auto_enabled:false});master=false;}
    else if(url==='/api/v1/bootstrap')data={status:{enabled:true},revision:9};
    else if(url==='/api/v1/personalization')data={available:true,ready:true,global:{timing_auto_enabled:master},revision:9};
    return new Response(JSON.stringify({data}),{headers:{'Content-Type':'application/json'}});
  };
  try{
    const state={authenticated:true,generation:0,client:new Client()},no=()=>{},root={setAttribute:no,focus:no};
    const functions=runInNewContext((await extractFunction('loadRoute'))+'\n'+(await extractFunction('mutate'))+'\n({loadRoute,mutate})',{
      state,AbortController,ApiError,normalizedRoute,freshnessLabel,disposeVoice:no,disposeHome:no,renderNavigation:no,root,replace:no,el:no,routeParts:route=>route.split('/'),current:gen=>state.generation===gen&&state.authenticated,renderTiming:no,hydrateOverview:async()=>{},renderOverview:(data,personal)=>states.push([data.status.enabled,personal.global.timing_auto_enabled]),setConnection:no,$:()=>({}),window:{scrollTo:no},requestError:error=>{throw error;},intro:no,toast:no});
    await functions.loadRoute('desk');await functions.loadRoute('timing');const button={disabled:false,textContent:'Сохранить скорость',setAttribute:no,removeAttribute:no,closest:()=>null};
    await functions.mutate(button,'timing.configure',{auto_enabled:false},9);await functions.loadRoute('desk');
    assert.deepEqual(states,[[true,true],[true,false]]);assert.equal(calls.filter(item=>item.url==='/api/v1/personalization').length,2);assert.equal(calls.filter(item=>item.url==='/api/v1/bootstrap').length,2);
    assert.equal(calls.filter(item=>item.url==='/api/v1/timing').length,2);assert.equal(calls.every(item=>item.options.cache==='no-store'),true);assert.equal(state.dirty,false);
  }finally{globalThis.fetch=previous;}
});
test('timing routes fetch only their own confirmed screen and opaque selected person',async()=>{
  const calls=[],rendered=[],state={authenticated:true,generation:0,client:{get:async path=>{calls.push(path);return {revision:7};}}};
  const no=()=>{},node={setAttribute:no,focus:no};
  const load=runInNewContext((await extractFunction('loadRoute'))+'\nloadRoute',{state,AbortController,normalizedRoute,freshnessLabel,disposeVoice:no,disposeHome:no,renderNavigation:no,root:node,replace:no,el:no,routeParts:route=>route.split('/'),current:gen=>state.generation===gen&&state.authenticated,renderTiming:data=>rendered.push(data.revision),setConnection:no,$:()=>({}),window:{scrollTo:no},requestError:error=>{throw error;},intro:no});
  await load('timing');await load('timing/opaque_person');assert.deepEqual(calls,['/timing','/timing?id=opaque_person']);assert.deepEqual(rendered,[7,7]);
});
test('limited calendar and empty calendar never describe unlisted time as free',async()=>{
  let tree;const shape=(tag,...children)=>({tag,children});
  const render=runInNewContext((await extractFunction('renderCalendar'))+'\nrenderCalendar',{rows:value=>Array.isArray(value)?value:[],el:shape,button:shape,pill:shape,notice:shape,card:shape,intro:shape,empty:shape,list:(items,_row,fallback)=>items.length?items:fallback,eventRow:shape,eventWhen:shape,replace:(_root,...nodes)=>{tree=nodes;},root:{},available:()=>false,formatDate});
  render({view:'today',date:'2026-10-06',events:[],proposals:[],limited:true});const output=JSON.stringify(tree);assert.match(output,/Показана только часть событий/);assert.match(output,/не гарантирует/);assert.doesNotMatch(output,/Неделя пока свободна/);
  render({view:'week',date:'2026-10-06',events:[],proposals:[],limited:false});assert.match(JSON.stringify(tree),/Ближайшие 7 дней/);
});

test('automatically proposed duration is explicit in both preview and final confirmation',async()=>{
  let tree;const actions=[];const shape=(tag,...children)=>({tag,children});
  const render=runInNewContext((await extractFunction('renderCalendarProposal'))+'\nrenderCalendarProposal',{
    disposeVoice(){},state:{},history:{replaceState(){}},renderNavigation(){},proposedDurationNotice,
    el:shape,card:shape,intro:shape,metadata:shape,notice:shape,linkButton:shape,eventWhen:()=> '15:00–15:30',
    actionButton:(label,action,payload,revision,options)=>{const node={label,action,payload,revision,options};actions.push(node);return node;},
    replace:(_root,...nodes)=>{tree=nodes;},root:{}});
  for(const proposed of [true,false]){
    actions.length=0;render({id:'opaque_proposal',revision:7,title:'Fixture',status:'awaiting',availability:'free',duration_proposed:proposed});
    const confirmation=actions.find(item=>item.action==='calendar.confirm');
    assert.equal(JSON.stringify(tree).includes('Длительность предложена автоматически'),proposed);
    assert.equal(confirmation.options.confirmation[1].includes('Собеседник её не подтверждал'),proposed);
    assert.equal(confirmation.revision,7);assert.equal(confirmation.payload.id,'opaque_proposal');
  }
  render({id:'opaque_proposal',revision:7,status:'awaiting',availability:'busy',duration_proposed:true});
  const serialized=JSON.stringify(tree);assert.match(serialized,/Длительность предложена автоматически/);assert.doesNotMatch(serialized,/'calendar.confirm'|"action":"calendar.confirm"/);
  for(const value of [false,undefined,'true',1])assert.equal(proposedDurationNotice({duration_proposed:value}),'');
});

test('calendar list labels provisional duration and demo preserves exact thirty-minute span',async()=>{
  let tree;const shape=(tag,...children)=>({tag,children});
  const render=runInNewContext((await extractFunction('renderCalendar'))+'\nrenderCalendar',{rows:value=>Array.isArray(value)?value:[],el:shape,button:shape,pill:shape,notice:shape,card:shape,intro:shape,empty:shape,list:shape,eventRow:shape,eventWhen:shape,replace:(_root,...nodes)=>{tree=nodes;},root:{},available:()=>false,formatDate});
  render({events:[],proposals:[{id:'opaque',duration_proposed:true}]});assert.match(JSON.stringify(tree),/30 минут предложены автоматически/);
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs');const client=new DemoClient(),item=(await client.get('/calendar?view=week')).proposals[0];
    assert.equal(item.duration_proposed,true);assert.equal(Date.parse(item.end)-Date.parse(item.start),30*60*1000);
    const owner=await client.action('calendar.prepare',{text:'Synthetic owner interval'},1);assert.equal(owner.draft.duration_proposed,false);
  }finally{globalThis.location=previous;}
});
test('calendar demo uses Moscow midnight and includes earlier today and all-day events',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient,demoCalendarWindow}=await import('./demo.mjs');const exact=demoCalendarWindow('today',new Date('2026-10-05T21:30:00Z'));
    assert.equal(exact.date,'2026-10-06');assert.equal(exact.start,Date.parse('2026-10-05T21:00:00Z'));assert.equal(exact.end-exact.start,86400000);
    assert.equal(demoCalendarWindow('week',new Date('2026-10-05T21:30:00Z')).end-exact.start,7*86400000);
    const client=new DemoClient(),window=demoCalendarWindow('today'),iso=ms=>new Date(ms).toISOString();
    const nextDay=new Date(window.end+3*3600000).toISOString().slice(0,10);
    client.events=[{id:'early',start:iso(window.start+60000),end:iso(window.start+120000)},
      {id:'all-day',start:window.date,end:nextDay,all_day:true},
      {id:'yesterday',start:iso(window.start-3600000),end:iso(window.start)},
      {id:'tomorrow',start:iso(window.end+60000),end:iso(window.end+120000)}];
    assert.deepEqual((await client.get('/calendar?view=today')).events.map(item=>item.id),['early','all-day']);
    assert.deepEqual((await client.get('/calendar?view=week')).events.map(item=>item.id),['early','all-day','tomorrow']);
  }finally{globalThis.location=previous;}
});
test('archive upload is explicit, bounded, same-origin, csrf-protected and never retried',async()=>{
  const original=globalThis.fetch;let calls=0,body;
  globalThis.fetch=async(url,args)=>{calls++;assert.equal(url,'/api/v1/archive/import');assert.equal(args.headers['X-CSRF-Token'],'fixture-csrf');body=args.body;return new Response(JSON.stringify({data:{imported:4,duplicates:1}}));};
  try{const client=new Client();client.csrf='fixture-csrf';const file=new Blob(['{"messages":[]}'],{type:'application/json'});
    const result=await client.importArchive(file,['opaque_person','opaque_person']);assert.equal(result.imported,4);assert.equal(body.get('file').name,'export.json');assert.equal(body.get('recipients'),'["opaque_person"]');assert.match(body.get('idempotency_key'),/^[0-9a-f]{32}$/);
    await assert.rejects(client.importArchive(file,[]),{code:'archive_invalid'});await assert.rejects(client.importArchive(file,['../../other']),{code:'archive_invalid'});await assert.rejects(client.importArchive(new Blob([new Uint8Array(16*1024*1024+1)]),['opaque_person']),{code:'archive_size_limit'});assert.equal(calls,1);
    globalThis.fetch=async()=>{calls++;throw new Error('offline');};await assert.rejects(client.importArchive(file,['opaque_person']),{code:'network'});assert.equal(calls,2);
  }finally{globalThis.fetch=original;}
});
test('demo storage deletion requires confirmation and does not remove unrelated files',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs');const client=new DemoClient();const before=await client.get('/storage');const selected=before.items[0].id;const pending=await client.action('storage.delete',{id:selected},before.revision);assert.equal((await client.get('/storage')).items.length,before.items.length);
    await client.action('storage.delete',{id:selected,confirmation_token:pending.confirmation.token},before.revision);const after=await client.get('/storage');assert.equal(after.items.length,before.items.length-1);assert.ok(after.items.some(item=>item.id===before.items[1].id));
  }finally{globalThis.location=previous;}
});
test('private demo facts require exact recipients and a friendship label grants nothing',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs');const client=new DemoClient();const data=await client.get('/privacy');assert.equal(data.recipients[0].trusted_group,'classmate');
    await assert.rejects(client.action('privacy.fact_save',{label:'Fixture',text:'Private synthetic fact',level:'trusted',allowed_recipient_ids:[]},data.revision),{code:'invalid_response'});
    await assert.rejects(client.action('privacy.fact_save',{label:'Fixture',text:'Private synthetic fact',level:'selected',allowed_recipient_ids:['unknown_account']},data.revision),{code:'invalid_response'});
    await client.action('privacy.fact_save',{label:'Fixture',text:'Private synthetic fact',level:'trusted',allowed_recipient_ids:[data.recipients[0].id]},data.revision);const updated=await client.get('/privacy');assert.deepEqual(updated.facts.at(-1).allowed_recipient_ids,[data.recipients[0].id]);
  }finally{globalThis.location=previous;}
});

test('demo requires explicit flag and exact loopback hostname',()=>{
  for(const hostname of ['localhost','127.0.0.1','[::1]'])assert.equal(isDemoLocation({hostname,search:'?demo=1'}),true);
  for(const hostname of ['example.com','localhost.example.com','127.0.0.2','::1'])assert.equal(isDemoLocation({hostname,search:'?demo=1'}),false);
  assert.equal(isDemoLocation({hostname:'localhost',search:''}),false);
  assert.equal(isDemoLocation({hostname:'localhost',search:'?demo=true'}),false);
});
test('paths cannot escape same-origin API prefix',()=>{
  for(const path of ['https://example.com/','//example.com','/../mail','/mail#leak','/mail\\x','/mail\nHost:x'])assert.throws(()=>assertRelativePath(path),ApiError);
  assert.equal(assertRelativePath('/mail?id=abc_%40x'),'/mail?id=abc_%40x');
});
test('date and timer formatting fail closed on missing or invalid values',()=>{
  assert.equal(formatDate('invalid'),'Дата не указана');assert.equal(formatDate(null),'Дата не указана');
  assert.equal(timeLeft('invalid'),'Завершён');assert.equal(timeLeft(null),'Завершён');
  assert.equal(timeLeft(120,0),'2:00');assert.equal(timeLeft(120,120001),'Завершён');
});
test('private diagnostic text is not reflected in common error messages',()=>{
  assert.doesNotMatch(safeMessage(new Error('PRIVATE BODY token=secret')),/PRIVATE|secret/);
  assert.doesNotMatch(safeMessage(new ApiError('unauthorized','PRIVATE BODY')),/PRIVATE/);
});
test('request identity uses fresh cryptographic random bytes',()=>{
  const a=requestId(),b=requestId();assert.match(a,/^[0-9a-f]{32}$/);assert.notEqual(a,b);
});
test('initials support Unicode, bound words and missing values',()=>{
  assert.equal(initials(' Елена Смирнова Третья '),'ЕС');assert.equal(initials(''),'С');assert.equal(initials('Даниил'),'Д');
});
test('authentication sends initData in JSON only and retains csrf only in memory',async()=>{
  const original=globalThis.fetch;const calls=[];
  globalThis.fetch=async(url,options)=>{calls.push({url,options});return new Response(JSON.stringify({data:{csrf_token:'test-csrf-1234567890123456'},revision:0}),{status:200});};
  try{const client=new Client();await client.authenticate('signed-initdata-synthetic');assert.equal(calls[0].url,'/api/v1/session');assert.equal(JSON.parse(calls[0].options.body).init_data,'signed-initdata-synthetic');assert.equal(calls[0].options.credentials,'same-origin');assert.equal(calls[0].options.redirect,'error');assert.equal(calls[0].options.cache,'no-store');assert.equal(calls[0].options.headers['X-CSRF-Token'],undefined);assert.equal(client.csrf,'test-csrf-1234567890123456');client.dispose();assert.equal(client.csrf,'');}finally{globalThis.fetch=original;}
});
test('missing or oversized initData never contacts the server',async()=>{
  const original=globalThis.fetch;let count=0;globalThis.fetch=()=>{count++;};
  try{const client=new Client();await assert.rejects(client.authenticate(''),{code:'unauthorized'});await assert.rejects(client.authenticate('a'.repeat(16385)),{code:'unauthorized'});assert.equal(count,0);}finally{globalThis.fetch=original;}
});
test('mutations include CSRF and revision and are never automatically retried',async()=>{
  const original=globalThis.fetch;let count=0;let call;
  globalThis.fetch=async(url,options)=>{count++;call={url,options};throw new TypeError('offline');};
  try{const client=new Client();client.csrf='csrf';await assert.rejects(client.action('calendar.confirm',{id:'synthetic'},7),{code:'network'});assert.equal(count,1);assert.equal(call.options.headers['X-CSRF-Token'],'csrf');const body=JSON.parse(call.options.body);assert.equal(body.revision,7);assert.match(body.idempotency_key,/^[0-9a-f]{32}$/);assert.equal(body.action,'calendar.confirm');}finally{globalThis.fetch=original;}
});
test('server wrapper revision retained and stale errors safely mapped',async()=>{
  const original=globalThis.fetch;
  try{globalThis.fetch=async()=>new Response(JSON.stringify({data:{items:[]},revision:42}),{status:200});assert.deepEqual(await new Client().get('/dialogs'),{items:[],revision:42});
    globalThis.fetch=async()=>new Response(JSON.stringify({error:{code:'stale',message:'PRIVATE database traceback'}}),{status:409});await assert.rejects(new Client().get('/dialogs'),error=>error.code==='stale'&&!error.message.includes('PRIVATE'));}finally{globalThis.fetch=original;}
});
test('oversized JSON and malformed responses are rejected',async()=>{
  const original=globalThis.fetch;
  try{globalThis.fetch=async()=>new Response('x'.repeat(524289),{status:200});await assert.rejects(new Client().get('/mail'),{code:'invalid_response'});
    globalThis.fetch=async()=>new Response('<html>private error</html>',{status:200});await assert.rejects(new Client().get('/mail'),{code:'invalid_response'});}finally{globalThis.fetch=original;}
});
test('cancelled navigation GET does not produce fake network error',async()=>{
  const original=globalThis.fetch;
  globalThis.fetch=async(_url,options)=>{if(options.signal.aborted)throw new DOMException('Aborted','AbortError');throw new Error('unexpected');};
  try{const controller=new AbortController();controller.abort();await assert.rejects(new Client().get('/mail',controller.signal),{name:'AbortError'});}finally{globalThis.fetch=original;}
});
test('production frontend persists only the isolated theme preference and no private content',async()=>{
  const app=await readFile(new URL('./app.mjs',import.meta.url),'utf8');const api=await readFile(new URL('./api.mjs',import.meta.url),'utf8');const html=await readFile(new URL('./index.html',import.meta.url),'utf8');const voice=await readFile(new URL('./voice.mjs',import.meta.url),'utf8');
  for(const expression of [/\.innerHTML\s*=/,/\.outerHTML\s*=/,/insertAdjacentHTML/,/document\.write\(/,/sessionStorage/,/indexedDB/,/\beval\(/,/new Function\(/])assert.doesNotMatch(app+api+voice,expression);
  assert.equal((app.match(/localStorage/g)||[]).length,1);assert.match(app,/appearanceStorage=globalThis\.localStorage/);assert.doesNotMatch(api+voice,/localStorage/);assert.doesNotMatch(app+voice,/\.(?:setItem|getItem|removeItem)\(/);
  assert.equal((api.match(/\.setItem\(/g)||[]).length,1);assert.match(api,/storage\?\.setItem\(THEME_KEY,preference\)/);
  assert.match(html,/https:\/\/telegram\.org\/js\/telegram-web-app\.js/);assert.doesNotMatch(html,/<script[^>]*>[^<\s]+/);assert.doesNotMatch(html,/on(?:click|load|error)\s*=/i);
  assert.match(app,/result\.confirmation\.token/);assert.match(app,/confirmation_token:result\.confirmation\.token/);assert.match(app,/state\.generation===gen/);
});
test('mail AI is reachable only through named explicit action',async()=>{
  const app=await readFile(new URL('./app.mjs',import.meta.url),'utf8');assert.equal((app.match(/'mail\.summarize'/g)||[]).length,1);assert.match(app,/actionButton\('Сделать сводку','mail\.summarize'/);
});
test('demo is synthetic and rejects direct destructive action without challenge',async()=>{
  const original=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs');const client=new DemoClient();const before=await client.get('/context?scope=personal');const challenge=await client.action('context.clear',{scope:'personal'},before.revision);assert.ok(challenge.confirmation.token);assert.equal((await client.get('/context?scope=personal')).text,before.text);
    await client.action('context.clear',{scope:'personal',confirmation_token:challenge.confirmation.token},before.revision);assert.equal((await client.get('/context?scope=personal')).text,'');
    await assert.rejects(client.action('context.clear',{scope:'personal',confirmation_token:challenge.confirmation.token},before.revision),{code:'stale'});
    globalThis.location={hostname:'example.com',search:'?demo=1'};assert.throws(()=>new DemoClient(),{code:'forbidden'});}finally{globalThis.location=original;}
});
test('active Grok list cannot clear the shared list and mail refresh returns screen',async()=>{
  const original=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs');const client=new DemoClient();const active=await client.get('/dialogs?view=active');assert.equal(active.can_clear,false);assert.equal(active.items.length,1);assert.equal(active.items[0].grok_style,'mock');const refreshed=await client.action('mail.refresh',{source:'university'},0);assert.equal(refreshed.items.length,1);assert.equal(refreshed.items[0].source,'university');assert.equal(refreshed.status,'ready');}finally{globalThis.location=original;}
});
test('saved personal model remains available for the next AI task',async()=>{
  const original=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs');const client=new DemoClient();await client.action('settings.set_model',{scope:'personal',model:'sol'},1);assert.equal((await client.get('/settings')).owner_model,'sol');assert.equal((await client.get('/settings')).model,'auto');}finally{globalThis.location=original;}
});

async function presentationHelpers(){
  const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8');
  const names=['rows','modelName','dialogModelHint','recentMemory','localFlag','countLabel','allDayRange','journalState','journalKind','journalDate','dateTime'];
  const functions=names.map(name=>{const start=source.indexOf('function '+name+'(');assert.ok(start>=0,name);const end=source.indexOf('\nfunction ',start+1);assert.ok(end>start,name);return source.slice(start,end);});
  return runInNewContext(source.match(/^const MODELS = .*;$/m)[0]+'\n'+functions.join('\n')+'\n({'+names.join(',')+'})',{formatDate});
}

test('dialog inheritance describes the actual global choice and preserves manual overrides',async()=>{
  const {dialogModelHint}=await presentationHelpers();
  assert.match(dialogModelHint({model:'auto',global_model:'sol'}),/Общий выбор — Для сложных задач/);
  assert.doesNotMatch(dialogModelHint({model:'auto',global_model:'sol'}),/по запросу/);
  assert.match(dialogModelHint({model:'auto',global_model:'luna'}),/Общий выбор — Стандартный/);
  assert.match(dialogModelHint({model:'auto',global_model:'auto'}),/Общий режим «Авто»/);
  assert.match(dialogModelHint({model:'luna',global_model:'sol'}),/^Режим «Стандартный» закреплён/);
  assert.doesNotMatch(dialogModelHint({model:'auto'}),/Общий выбор — (Для сложных задач|Стандартный)/);
});

test('memory preview is bounded to the last five real text records without rewriting them',async()=>{
  const {recentMemory}=await presentationHelpers();
  const records=Array.from({length:8},(_,index)=>({role:index%2?'owner':'human',text:'Запись '+index,voice:index===7}));
  records.splice(3,0,null,{text:42});const before=JSON.stringify(records);
  const result=recentMemory({memory_recent:records});
  assert.equal(result.length,5);assert.equal(result[0].text,'Запись 3');assert.equal(result[4].voice,true);
  assert.equal(JSON.stringify(records),before);assert.equal(recentMemory({}).length,0);
  const text='<img src=x onerror=alert(1)> & текст';assert.equal(recentMemory({memory_recent:[{text}]})[0].text,text);
});

test('local status distinguishes missing counts, zero, partial scans and disabled features',async()=>{
  const {countLabel,localFlag}=await presentationHelpers();
  assert.equal(countLabel(0),'0');assert.equal(countLabel(12,true),'12 или больше');
  for(const value of [null,undefined,-1,1.5,'10'])assert.equal(countLabel(value),'Не удалось проверить');
  assert.equal(localFlag('disabled'),'Выключено');assert.equal(localFlag('invalid'),'Нужна проверка');
  assert.equal(localFlag('configured'),'Настроено');assert.equal(localFlag(undefined),'Не проверено');
});

test('all-day calendar range does not include the exclusive final Google date',async()=>{
  const {allDayRange}=await presentationHelpers();
  assert.equal(allDayRange({start:'2026-09-14',end:'2026-09-15'}),formatDate('2026-09-14',{time:false}));
  assert.equal(allDayRange({start:'2026-09-14',end:'2026-09-17'}),formatDate('2026-09-14',{time:false})+' — '+formatDate('2026-09-16',{time:false}));
  assert.equal(allDayRange({start:'2026-09-14',end:'invalid'}),formatDate('2026-09-14',{time:false}));
});

test('journal labels separate saved text from confirmed or uncertain Telegram delivery',async()=>{
  const {journalState,journalDate,journalKind}=await presentationHelpers();
  assert.equal(journalState('ready').label,'Текст готов');assert.match(journalState('ready').message,/ещё не подтверждена/);
  assert.equal(journalState('delivered').label,'Доставлено в Telegram');assert.match(journalState('uncertain').message,/Автоматического повтора нет/);
  assert.equal(journalState('invalid').label,'Статус неизвестен');assert.equal(journalKind('delete'),'Удаление сообщения');
  assert.equal(journalDate(1789372800),formatDate(1789372800000));assert.equal(journalDate('1789372800'),'Дата не указана');
});

test('voice upload is explicit multipart with csrf, bounded purpose and no automatic retry',async()=>{
  const original=globalThis.fetch;let count=0,options;
  globalThis.fetch=async(url,args)=>{count++;options=args;assert.equal(url,'/api/v1/voice/transcribe');return new Response(JSON.stringify({data:{text:'Полная расшифровка'},revision:0}));};
  try{const client=new Client();client.csrf='synthetic-csrf';const blob=new Blob(['synthetic fixture'],{type:'audio/webm;codecs=opus'});
    assert.equal(await client.transcribe(blob,'ask'),'Полная расшифровка');assert.equal(count,1);assert.equal(options.headers['Content-Type'],undefined);assert.equal(options.headers['X-CSRF-Token'],'synthetic-csrf');assert.equal(options.body.get('purpose'),'ask');assert.equal(options.body.get('audio').name,'recording.webm');assert.match(options.body.get('idempotency_key'),/^[a-f0-9]{32}$/);
    await assert.rejects(client.transcribe(blob,'context'),{code:'voice_invalid'});await assert.rejects(client.transcribe(new Blob(['x'],{type:'text/plain'}),'ask'),{code:'voice_invalid'});await assert.rejects(client.transcribe(new Blob([new Uint8Array(5*1024*1024+1)],{type:'audio/webm'}),'ask'),{code:'voice_invalid'});assert.equal(count,1);
    globalThis.fetch=async()=>{count++;throw new TypeError('synthetic timeout');};await assert.rejects(client.transcribe(blob,'calendar_draft'),{code:'network'});assert.equal(count,2);
  }finally{globalThis.fetch=original;}
});

test('Safari MP4 codec MIME parameters retain audio base type and the correct filename',async()=>{
  const original=globalThis.fetch;let calls=0;
  globalThis.fetch=async(_url,options)=>{calls++;assert.equal(options.body.get('audio').name,'recording.m4a');return new Response(JSON.stringify({data:{text:'Safari fixture'},revision:0}));};
  try{const client=new Client();for(const type of ['audio/mp4;codecs=mp4a.40.2','audio/mp4; codecs="mp4a.40.2"'])assert.equal(await client.transcribe(new Blob(['synthetic'],{type}),'ask'),'Safari fixture');
    for(const type of ['video/mp4;codecs=mp4a.40.2','text/plain;audio/mp4','application/octet-stream'])await assert.rejects(client.transcribe(new Blob(['x'],{type}),'ask'),{code:'voice_invalid'});assert.equal(calls,2);
  }finally{globalThis.fetch=original;}
});

import {VoiceRecorder,recordingType,voiceProblem,MAX_VOICE_BYTES,createVoiceInput} from './voice.mjs';
function recorderFixture(){
  let stopped=0,instance,timed,cleared=0;const stream={getTracks:()=>[{stop(){stopped++;}}]};
  class Recorder {static isTypeSupported(type){return type==='audio/webm;codecs=opus';}constructor(_stream,options){instance=this;this.mimeType=options.mimeType;this.state='inactive';}start(){this.state='recording';}stop(){this.state='inactive';}chunk(size){this.ondataavailable?.({data:new Blob([new Uint8Array(size)])});}finish(){this.onstop?.();}}
  const controller=new VoiceRecorder({mediaDevices:{getUserMedia:async()=>stream},Recorder,timer:(fn,ms)=>{timed={fn,ms};return 1;},clear:()=>{cleared++;},now:()=>100});
  return {controller,stream,Recorder,get instance(){return instance;},get stopped(){return stopped;},get timed(){return timed;},get cleared(){return cleared;}};
}

test('voice capture chooses supported formats and reports denied microphone without provider details',()=>{
  assert.equal(recordingType(undefined),'');assert.equal(recordingType({isTypeSupported:()=>false}),'');
  assert.equal(recordingType({isTypeSupported:type=>type==='audio/mp4'}),'audio/mp4');
  assert.match(voiceProblem({name:'NotAllowedError',message:'private'}),/не разрешён/);assert.doesNotMatch(voiceProblem({name:'Other',message:'private'}),/private/);
});

test('browser timer functions retain their required global receiver during voice cleanup',()=>{
  const original=globalThis.clearTimeout;let calls=0;
  globalThis.clearTimeout=function(){assert.equal(this,globalThis);calls++;};
  try{const recorder=new VoiceRecorder();recorder.reset();recorder.dispose();assert.equal(calls,2);}finally{globalThis.clearTimeout=original;}
});

test('recording and preview make no network call; stop releases microphone and keeps bounded blob',async()=>{
  const original=globalThis.fetch;let calls=0;globalThis.fetch=()=>{calls++;throw new Error('unexpected');};
  try{const f=recorderFixture();await f.controller.start();assert.equal(f.controller.state,'recording');assert.equal(f.timed.ms,59000);f.instance.chunk(200);f.controller.stop();assert.equal(f.stopped,1);assert.equal(f.controller.state,'stopping');f.instance.finish();assert.equal(f.controller.state,'preview');assert.equal(f.controller.blob.size,200);assert.equal(calls,0);f.controller.dispose();assert.equal(f.controller.blob,null);}finally{globalThis.fetch=original;}
});

test('cancelled and disposed permission requests stop late streams without starting a recorder',async()=>{
  for(const dispose of [false,true]){let resolve,stopped=0,created=0;class Recorder{static isTypeSupported(){return true;}constructor(){created++;}}
    const recorder=new VoiceRecorder({mediaDevices:{getUserMedia:()=>new Promise(done=>{resolve=done;})},Recorder});const pending=recorder.start();assert.equal(recorder.state,'requesting');dispose?recorder.dispose():recorder.reset();resolve({getTracks:()=>[{stop(){stopped++;}}]});await pending;assert.equal(created,0);assert.equal(stopped,1);assert.equal(recorder.blob,null);
  }
});

test('recording size limit discards all chunks and stale stop callbacks cannot resurrect audio',async()=>{
  const f=recorderFixture();await f.controller.start();const oldStop=f.instance.onstop;f.instance.chunk(MAX_VOICE_BYTES+1);assert.equal(f.controller.state,'error');assert.equal(f.stopped,1);assert.equal(f.controller.blob,null);assert.equal(f.controller.chunks.length,0);oldStop();assert.equal(f.controller.blob,null);assert.equal(f.controller.state,'error');
});

test('recording timer stops and encoder failure releases every capture resource',async()=>{
  const f=recorderFixture();await f.controller.start();f.instance.chunk(10);f.timed.fn();assert.equal(f.controller.state,'stopping');assert.equal(f.stopped,1);f.instance.finish();assert.equal(f.controller.state,'preview');await f.controller.start();f.instance.onerror({error:{name:'NotReadableError'}});assert.equal(f.controller.state,'error');assert.equal(f.stopped,2);assert.equal(f.controller.blob,null);
});

test('voice component uploads only on explicit button and disposes playback and capture on background',async()=>{
  // Synthetic DOM/media doubles verify component lifecycle, not real microphone support.
  const saved=new Map(['document','navigator','MediaRecorder','isSecureContext'].map(name=>[name,Object.getOwnPropertyDescriptor(globalThis,name)]));
  const events=new Map(),played=[];let latest,stopped=0,uploads=0,received='';
  class Element{constructor(tag){this.tag=tag;this.children=[];this.listeners={};this.attributes={};this.textContent='';}append(...items){this.children.push(...items);}replaceChildren(...items){this.children=items;}setAttribute(k,v){this.attributes[k]=v;}removeAttribute(k){delete this.attributes[k];played.push('remove:'+k);}addEventListener(k,v){this.listeners[k]=v;}insertBefore(item,before){this.children.splice(this.children.indexOf(before),0,item);}pause(){played.push('pause');}load(){played.push('load');}}
  const doc={hidden:false,createElement:tag=>new Element(tag),addEventListener:(name,fn)=>events.set(name,fn),removeEventListener:(name,fn)=>{if(events.get(name)===fn)events.delete(name);}};
  class Recorder{static isTypeSupported(type){return type==='audio/webm;codecs=opus';}constructor(_stream,options){latest=this;this.mimeType=options.mimeType;this.state='inactive';}start(){this.state='recording';}stop(){this.state='inactive';this.ondataavailable?.({data:new Blob(['synthetic sound'])});this.onstop?.();}}
  const globals={document:doc,navigator:{mediaDevices:{getUserMedia:async()=>({getTracks:()=>[{stop(){stopped++;}}]})}},MediaRecorder:Recorder,isSecureContext:true};
  for(const [name,value]of Object.entries(globals))Object.defineProperty(globalThis,name,{value,configurable:true});
  let component;const buttons=()=>{const find=node=>[...(node.tag==='button'?[node]:[]),...node.children.flatMap(find)];return find(component.node);};const click=async text=>{const button=buttons().find(node=>node.textContent===text);assert.ok(button,text);await button.listeners.click();await Promise.resolve();};
  try{
    component=createVoiceInput({purpose:'ask',onText:text=>{received=text;},transcribe:async(blob,purpose)=>{uploads++;assert.equal(purpose,'ask');assert.ok(blob.size);return 'Проверяемый текст';}});
    await click('Записать голосом');assert.equal(uploads,0);assert.equal(latest.state,'recording');await click('Остановить');assert.equal(uploads,0);assert.equal(received,'');
    await click('Расшифровать');assert.equal(uploads,1);assert.equal(received,'Проверяемый текст');assert.deepEqual(played.slice(0,3),['pause','remove:src','load']);
    await click('Записать голосом');doc.hidden=true;events.get('visibilitychange')();assert.equal(latest.state,'inactive');assert.equal(stopped,2);assert.equal(uploads,1);
    component.dispose();assert.equal(events.size,0);assert.equal(component.node.children.length,0);
  }finally{component?.dispose();for(const[name,descriptor]of saved)descriptor?Object.defineProperty(globalThis,name,descriptor):delete globalThis[name];}
});


test('overview loads each real section independently and errors never look like unloaded mail',async()=>{
  const pending=new Map(),renders=[],calls=[],state={authenticated:true,route:'desk',generation:4,client:{get:(path,signal)=>{calls.push(path);assert.ok(signal);return new Promise((resolve,reject)=>pending.set(path,{resolve,reject}));}}};
  const hydrate=runInNewContext((await extractFunction('hydrateOverview'))+'\nhydrateOverview',{state,current:gen=>gen===state.generation&&state.authenticated,disposeHome(){},renderOverview:data=>renders.push(structuredClone(data)),rows:items=>Array.isArray(items)?items:[],safeMessage,requestError:()=>{state.authenticated=false;}});
  const run=hydrate({owner:{name:'Fixture'}},{},4,new AbortController().signal);
  assert.deepEqual(calls,['/dialogs?offset=0','/mail?source=all','/calendar?view=today','/drafts?offset=0']);
  assert.equal(overviewCount(renders[0],'mail').value,'Загрузка…');
  pending.get('/drafts?offset=0').resolve({available:true,ready:true,pending_count:7,items:[]});pending.get('/calendar?view=today').resolve({events:[{id:'today'}],limited:false});await new Promise(resolve=>setImmediate(resolve));
  assert.equal(renders.at(-1).counts.events,1);assert.equal(renders.at(-1).counts_meta.mail.status,'loading');
  pending.get('/mail?source=all').reject(new ApiError('network','offline'));
  pending.get('/dialogs?offset=0').resolve({items:[{id:'person'}],total:37,has_more:true});await run;
  assert.equal(overviewCount(renders.at(-1),'mail').value,'Нет связи');assert.equal(renders.at(-1).counts.dialogs,37);
  assert.equal(renders.at(-1).counts_meta.dialogs.scope,'total');assert.equal(renders.at(-1).events[0].id,'today');assert.equal(renders.at(-1).approvals.pending_count,7);
});

test('late overview section response cannot overwrite a later route or retain auth failure',async()=>{
  const pending=[],renders=[],state={authenticated:true,route:'desk',generation:1,client:{get:()=>new Promise(resolve=>pending.push(resolve))}};
  const hydrate=runInNewContext((await extractFunction('hydrateOverview'))+'\nhydrateOverview',{state,current:gen=>gen===state.generation&&state.authenticated,disposeHome(){},renderOverview:data=>renders.push(data),rows:items=>Array.isArray(items)?items:[],safeMessage,requestError(){throw new Error('not expected');}});
  const run=hydrate({}, {},1,new AbortController().signal);state.generation=2;state.route='mail';pending.forEach(resolve=>resolve({items:[]}));await run;assert.equal(renders.length,1);
});

test('overnight calendar display uses only current-day segment and preserves clear continuation',async()=>{
  const eventWhen=runInNewContext((await extractFunction('eventWhen'))+'\neventWhen',{timeOnly:value=>value.slice(11,16),dateTime:value=>value,allDayRange:()=>''});
  const label=eventWhen({start:'2026-10-06T23:00:00+03:00',display_start:'2026-10-07T00:00:00+03:00',display_end:'2026-10-07T02:00:00+03:00',continued_from_previous_day:true});
  assert.equal(label,'00:00 — 02:00 · началось вчера');assert.doesNotMatch(label,/6 окт|23:00/);
  assert.equal(eventWhen({display_start:'2026-10-07T22:00:00+03:00',display_end:'2026-10-08T00:00:00+03:00',continues_next_day:true}),'22:00 — 24:00 · продолжится завтра');
});

test('demo search covers name and tag and preserves page navigation and hidden privacy',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs');const client=new DemoClient();
    assert.equal((await client.get('/dialogs?search='+encodeURIComponent('СМИРНОВА'))).items[0].id,'demo_elena');
    assert.equal((await client.get('/dialogs?search=%40danil')).items[0].id,'demo_danil');
    client.dialogs.push(...Array.from({length:25},(_,i)=>({id:'page'+i,name:'Студент '+i,username:'student'+i})));
    const page=await client.get('/dialogs?search='+encodeURIComponent('студент')+'&offset=20');assert.equal(page.total,25);assert.equal(page.items.length,5);
    client.hidden=true;assert.equal((await client.get('/dialogs?search=%40danil')).items.length,0);
  }finally{globalThis.location=previous;}
});

test('contact picker only accepts a server link for this bot and never opens stale action results',async()=>{
  for(const [url,expected]of [['https://t.me/SyntheticBot?start=contacts',true],['https://t.me/SyntheticBot?start=contact_link_'+'x'.repeat(24),true],['https://t.me/OtherBot?start=contacts',false],['https://t.me/SyntheticBot?start=contacts&redirect=x',false],['https://t.me/SyntheticBot?start=contact_link_raw',false]]){
    const errors=[],opened=[],state={generation:1,mutating:0,contactsRevision:4,client:{action:async(action,payload,revision)=>{assert.equal(action,'contact.pick');assert.equal(payload.id,'opaque_contact');assert.equal(revision,4);return {url};}}};
    const open=runInNewContext((await extractFunction('openContactPicker'))+';openContactPicker',{state,ApiError,current:()=>true,botLink:()=> 'https://t.me/SyntheticBot',telegram:{openTelegramLink:url=>opened.push(url)},toast(){},requestError:error=>errors.push(error)});
    await open({id:'opaque_contact'});assert.equal(opened.length,Number(expected));assert.equal(errors.length,Number(!expected));assert.equal(state.mutating,0);
  }
  const state={mutating:0,generation:1,contactsRevision:4,client:{action:async()=>({url:'https://t.me/SyntheticBot?start=contacts'})}};
  const open=runInNewContext((await extractFunction('openContactPicker'))+';openContactPicker',{state,current:()=>false,botLink:()=>{throw Error('stale response used');}});await open();assert.equal(state.mutating,0);
});

test('return from native contact picker refreshes canonical list without waiting30seconds',async()=>{
  const routes=[],state={authenticated:true,pickerPending:true,hiddenAt:Date.now()-1000,dirty:false,mutating:0,contactSelection:{clear(){routes.push('cleared');}}};
  const resume=runInNewContext((await extractFunction('resumeAfterPause'))+';resumeAfterPause',{state,document:{hidden:false},Date,navigate:async route=>routes.push(route)});await resume();assert.deepEqual(routes,['cleared','contacts']);assert.equal(state.pickerPending,false);
});

test('contact session cleanup drops temporary selection and search state only',async()=>{
  let cleared=0;const state={contactSelection:{clear(){cleared++;}},contactFilters:{query:'private'},contactsRevision:7,privacyFilters:{query:'private'},pickerPending:true,theme:'dark'};
  const clear=runInNewContext((await extractFunction('clearContactState'))+';clearContactState',{state});clear();assert.equal(cleared,1);assert.deepEqual(Object.keys(state),['theme']);
  assert.equal(normalizedRoute('contacts'),'contacts');assert.equal(normalizedRoute('contacts/opaque_id'),'contacts/opaque_id');assert.equal(normalizedRoute('contacts/a/b'),'overview');
});

test('demo recipient grants can be explicitly cleared without granting rights from category',async()=>{
  const previous=globalThis.location;globalThis.location={hostname:'localhost',search:'?demo=1'};
  try{const {DemoClient}=await import('./demo.mjs');const client=new DemoClient(),view=await client.get('/privacy');
    assert.deepEqual(view.recipients[0].available_fact_ids,['demo_fact_1']);
    await client.action('privacy.recipient',{id:'demo_danil',stealth:true,trusted_group:'selected',custom_style:'',allowed_fact_ids:[]},view.revision);
    assert.equal((await client.get('/privacy')).facts[0].allowed_recipient_ids.length,0);
    await client.action('privacy.recipient',{id:'demo_elena',stealth:true,trusted_group:'my_students',custom_style:'',allowed_fact_ids:['demo_fact_1']},client.revision);
    assert.deepEqual((await client.get('/privacy')).facts[0].allowed_recipient_ids,['demo_elena']);
  }finally{globalThis.location=previous;}
});


test('business spending alert is informational and discloses incomplete estimates',async()=>{
 const render=runInNewContext((await extractFunction('businessCostNotice'))+';businessCostNotice',{notice:(text,kind)=>({text,kind})});
 assert.equal(render({business_alert:{exceeded:false}}),null);
 const result=render({business_alert:{exceeded:true,threshold_usd:1,unknown_usage_calls:2}});
 assert.match(result.text,/ориентир \$1/);assert.match(result.text,/ответы не отключены/);assert.match(result.text,/фактическая сумма может быть выше/);
});

test('authenticated reads send session CSRF in a header for legacy WebViews',async()=>{
 const original=globalThis.fetch;let headers;
 globalThis.fetch=async(_url,options)=>{headers=options.headers;return new Response(JSON.stringify({data:{items:[]},revision:0}));};
 try{const client=new Client();client.csrf='memory-only-test-token';await client.get('/contacts');assert.equal(headers['X-CSRF-Token'],'memory-only-test-token');}finally{globalThis.fetch=original;}
});
