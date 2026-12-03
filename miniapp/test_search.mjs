import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {runInNewContext} from 'node:vm';
import {contactQuery} from './contacts.mjs';
import {normalizedRoute,safeMessage,ApiError} from './api.mjs';

const source=await readFile(new URL('./app.mjs',import.meta.url),'utf8');
const fn=source.slice(source.indexOf('function renderSearch(){'),source.indexOf('\nasync function navigate('));
function fixture(query=''){
  const nodes=[],calls=[],errors=[],routes=[],timers=new Set();
  const el=(tag,attrs={},...children)=>{
    const n={tag,attrs,children:children.flat(Infinity).filter(v=>v!==false&&v!=null),value:attrs.value||'',listeners:{},disabled:!!attrs.disabled,
      addEventListener(k,fn){this.listeners[k]=fn;},replaceChildren(...v){this.children=v.flat(Infinity);},setAttribute(k,v){this.attrs[k]=v;},removeAttribute(k){delete this.attrs[k];}};
    nodes.push(n);return n;
  };
  const root=el('main'),state={generation:1,authenticated:true,searchQuery:query,controller:{signal:undefined},client:{get:path=>new Promise((resolve,reject)=>calls.push({path,resolve,reject}))}};
  const button=(label,click,kind,attrs={})=>el('button',{...attrs,click},label);
  const render=runInNewContext(fn+';renderSearch',{state,root,el,button,contactQuery,encodeURIComponent,safeMessage,current:gen=>state.authenticated&&gen===state.generation,
    available:()=>true,rows:v=>Array.isArray(v)?v:[],fileState:()=>'',navigate:r=>routes.push(r),requestError:e=>{errors.push(e);state.authenticated=false;},
    replace:(n,...v)=>n.replaceChildren(...v),intro:(...v)=>el('header',{},v),card:(...v)=>el('section',{},v),notice:(...v)=>el('aside',{},v),field:(...v)=>el('label',{},v),
    empty:(...v)=>el('p',{},v),list:(items,render,fallback)=>items.length?el('ul',{},items.map(render)):fallback,linkButton:(label,route)=>button(label,()=>routes.push(route)),
    setTimeout:fn=>{timers.add(fn);return fn;},clearTimeout:id=>timers.delete(id)});
  const text=n=>typeof n==='string'?n:n&&typeof n==='object'?(n.children||[]).map(text).join(' '):'';
  const all=(n=root)=>[n,...(n.children||[]).filter(v=>v&&typeof v==='object').flatMap(v=>all(v))];
  return {root,state,render,calls,errors,routes,nodes,text:()=>text(root),all,flush:()=>new Promise(r=>setImmediate(r)),search:value=>{const n=nodes.find(n=>n.attrs['aria-label']==='Общий поиск');n.value=value;n.listeners.keydown({key:'Enter',preventDefault(){}});}};
}

test('search is a known route and empty search does not enumerate private data',()=>{
  assert.equal(normalizedRoute('search'),'search');const f=fixture();f.render();assert.equal(f.calls.length,0);assert.match(f.text(),/Один запрос/);
});
test('one query reaches the three real paged search endpoints with literal encoding',async()=>{
  const f=fixture();f.render();f.search('Иван & x=1');assert.equal(f.calls.length,3);
  for(const c of f.calls){const u=new URL(c.path,'http://localhost');assert.equal(u.searchParams.get(u.pathname==='/contacts'?'query':'search'),'Иван & x=1');assert.equal(u.searchParams.get('offset'),'0');assert.equal(u.searchParams.has('x'),false);c.resolve({items:[]});}
  await f.flush();assert.match(f.text(),/Совпадений нет/);assert.equal(f.routes.length,0);
});
test('new search and leaving the page reject old responses without showing stale private data',async()=>{
  const f=fixture();f.render();f.search('old');f.search('new');
  f.calls.slice(3).forEach(c=>c.resolve({items:[{id:'fresh',name:'NEW RESULT'}]}));await f.flush();
  f.calls.slice(0,3).forEach(c=>c.resolve({items:[{id:'old',name:'OLD RESULT'}]}));await f.flush();
  assert.match(f.text(),/NEW RESULT/);assert.doesNotMatch(f.text(),/OLD RESULT/);
  f.search('late');f.state.generation++;f.calls.slice(6).forEach(c=>c.resolve({items:[{id:'late',name:'LATE RESULT'}]}));await f.flush();assert.doesNotMatch(f.text(),/LATE RESULT/);
});
test('one source failure leaves other results usable and is not reported as no matches',async()=>{
  const f=fixture('course');f.render();f.calls[0].reject(new ApiError('unavailable','private server trace'));
  f.calls[1].resolve({items:[{id:'person',name:'Known person'}]});f.calls[2].resolve({items:[]});await f.flush();
  assert.match(f.text(),/Поиск здесь не завершён/);assert.match(f.text(),/Known person/);assert.doesNotMatch(f.text(),/private server trace/);assert.equal(f.state.authenticated,true);
});
test('unauthorized search expires the screen and drops parallel late results',async()=>{
  const f=fixture('course');f.render();f.calls[0].reject(new ApiError('expired_session','',401));await f.flush();
  f.calls.slice(1).forEach(c=>c.resolve({items:[{id:'secret',name:'DO NOT SHOW'}]}));await f.flush();assert.equal(f.errors.length,1);assert.doesNotMatch(f.text(),/DO NOT SHOW/);
});
test('file result clears a previous send request and opens only its opaque detail',async()=>{
  const f=fixture('lecture');f.state.fileRequest={id:'old_request'};f.state.fileSource='gmail';f.render();
  f.calls.forEach((c,i)=>c.resolve({items:i===2?[{id:'file_1',name:'<script>inert</script>'}]:[]}));await f.flush();
  const row=f.all().find(n=>n.tag==='button'&&n.attrs.class==='row-link');row.attrs.onClick();
  assert.deepEqual(f.routes,['files/file_1']);assert.equal(f.state.fileRequest,undefined);assert.equal(f.state.fileReturn,'search');assert.equal(f.state.fileSource,'telegram');assert.equal(f.nodes.some(n=>n.tag==='script'),false);
});
test('each search source paginates its own results without restarting the other sources',async()=>{
  const f=fixture('course');f.render();f.calls.forEach((c,i)=>c.resolve({items:[{id:'row',name:'Result'}],next_offset:i===0?30:null}));await f.flush();
  const next=f.all().find(n=>n.tag==='button'&&!n.disabled&&n.children.includes('Ещё'));next.attrs.click();assert.equal(f.calls.length,4);
  assert.equal(new URL(f.calls[3].path,'http://localhost').searchParams.get('offset'),'30');assert.ok(f.calls[3].path.startsWith('/contacts?'));
  f.calls[3].resolve({items:[{id:'row2',name:'Second page'}],next_offset:null});await f.flush();assert.match(f.text(),/Second page/);assert.match(f.text(),/Страница 2/);
});
