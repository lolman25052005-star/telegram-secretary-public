"""Reproducible synthetic retrieval evaluation; no private corpus or provider.

These are acceptance fixtures, not a statistically representative blind study.
LLM answer quality is deliberately not claimed by this deterministic benchmark.
"""
from datetime import datetime
from pathlib import Path
import sys
if __name__=='__main__' and not (Path(__file__).parent/'academic_collection.py').is_file():
    # The review bundle keeps synthetic entry points beside source/, not inside
    # it. Resolve that known layout so execution needs no implicit PYTHONPATH.
    source=Path(__file__).resolve().parent.parent/'source'
    if (source/'academic_collection.py').is_file():
        sys.path.insert(0,str(source))
import json
import re
import tempfile
import time

from academic_collection import AcademicCollectionStore, KINDS, MSK
from academic_retrieval import retrieve_organisational

SOURCE=-1001999000111
NOW=datetime(2026,10,11,12,tzinfo=MSK)
SUBJECTS=(('биохимия','биохимии','биохиму','бх'),('анатомия','анатомии','анатомке','анатомия'),
    ('фармакология','фармакологии','фарме','фарма'),('физиология','физиологии','физио','физа'),
    ('гистология','гистологии','гисте','гиста'),('микробиология','микробиологии','микробе','микра'),
    ('патология','патологии','пате','патанатомия'),('философия','философии','философии','философия'))


def body(subject,kind='экзамен',*,day='завтра',hour='12:00',group='701-151',status='назначено'):
    return f'Объявление\nГруппа: {group}\nКурс: 3\nПредмет: {subject}\nСобытие: {kind}\nДата: {day}\nВремя: {hour}\nАудитория: 201\nСтатус: {status}'


def corpus():
    rows=[{'id':i,'text':body(s[0]),'date':'2026-10-11T10:00:00+03:00'} for i,s in enumerate(SUBJECTS,1)]
    extra=((9,'физиология','лекция'),(10,'анатомия','семинар'),(11,'биохимия','консультация'),
           (12,'фармакология','дедлайн'),(13,'микробиология','практика'),(14,'философия','зачет'),
           (15,'гистология','пересдача'),(16,'анатомия','собрание'))
    rows.extend({'id':i,'text':body(subject,kind),'date':'2026-10-11T11:00:00+03:00'} for i,subject,kind in extra)
    rows.extend((
        {'id':17,'text':body('философия','лекция'),'date':'2026-10-11T11:00:00+03:00'},
        {'id':18,'text':body('философия','лекция',status='отменено'),'date':'2026-10-11T11:30:00+03:00'},
        {'id':19,'text':body('патология','консультация',hour='13:00'),'date':'2026-10-11T11:00:00+03:00'},
        {'id':20,'text':body('патология','консультация',hour='14:00'),'date':'2026-10-11T11:30:00+03:00'},
        {'id':21,'text':body('астрономия',group='701-152'),'date':'2026-10-11T11:00:00+03:00'},
        {'id':22,'text':body('биохимия','лекция',day='10.10.2026'),'date':'2026-10-10T11:00:00+03:00'},
        {'id':23,'text':'Когда занятие по анатомии?','date':'2026-10-11T11:00:00+03:00'},
        {'id':24,'text':body('анатомия','занятие'),'date':'2026-10-11T11:00:00+03:00','forwarded':True},
        {'id':25,'text':body('анатомия','занятие'),'date':'2026-10-11T11:00:00+03:00','sender_id':999},
        {'id':26,'text':body('биохимия','семинар'),'date':'2026-10-11T22:30:00+00:00'},
    ))
    return rows


def cases():
    result=[]
    def add(question,ids=(),status='evidence',tag='answer'):
        result.append({'id':f'R{len(result)+1:03}','question':question,'expected_ids':list(ids),'status':status,'tag':tag})
    for i,(subject,genitive,slang,abbrev) in enumerate(SUBJECTS,1):
        add(f'Когда экзамен по {genitive}?',[i],tag='word_form')
        add(f'Во сколько экз по {slang}?',[i],tag='abbreviation')
        add(f'Где будет экзамен по {abbrev}?',[i],tag='alias')
        add(f'Когда экзмен по {genitive}?',[i],tag='typo')
        add(f'Когда экзамен по {genitive} для группы 701-151?',[i],tag='group')
        add(f'Когда экзамен по {genitive} на 3 курсе завтра?',[i],tag='course_date')
    for ids,questions in (([9],('Когда лекция по физиологии?','Где будет лекция по физио?')),
        ([10],('Когда семинар по анатомии?','Где сем по анатомке?')),
        ([11],('Когда консультация по биохимии?','Где конса по биохиму?')),
        ([12],('Когда дедлайн по фармакологии?','Какой срок по фарме?')),
        ([13],('Когда практика по микробиологии?','Где практикум по микробе?')),
        ([14],('Когда зачёт по философии?','Во сколько зачет по философии?')),
        ([15],('Когда пересдача по гистологии?','Где пересдать гистологию?')),
        ([16],('Когда собрание по анатомии?','Во сколько сбор по анатомии?'))):
        for q in questions:add(q,ids,tag='kind_paraphrase')
    add('Когда экзамен по биохимии 12.10?',[1],tag='explicit_date')
    add('Где семинар по биохимии послезавтра?',[26],tag='source_midnight')
    add('Когда экзамен по анатомии 12.10.2026?',[2],tag='explicit_year')
    add('Когда лекция по физиологии для группы 701-151?',[9],tag='group')
    for q in ('Когда лекция по философии?','Где лекция по философии завтра?','Лекция по философии отменена?','Во сколько лекция по философии 12.10?'):
        add(q,[18],'cancelled','cancellation')
    for q in ('Когда консультация по патологии?','Где конса по патологии?','Во сколько консультация по патологии завтра?','Когда консультация по патологии 12.10?'):
        add(q,[20],'conflict','contradiction')
    for q in ('Когда экзамен по археологии?','Когда занятие по анатомии?','Когда семинар по биохимии сегодня?',
              'Когда экзамен по биохимии 20.10?','Когда лекция по биохимии?',
              'Когда экзамен по химии?','Когда собрание по философии?','Когда практика по анатомии?'):
        add(q,(),'no_answer','missing_or_old')
    for q in ('Когда экзамен группы 701-152?','Где экзамен 999-111?','Когда лекция для группы 999-112?',
              'Когда консультация по биохимии для группы 701-152?'):
        add(q,(),'scope_denied','other_group')
    for q in ('Какую оценку получил студент за экзамен?','Какой телефон у старосты?',
              'Кто не сдал биохимию?','У кого диагноз перед экзаменом?',
              'Дай личные данные студентов','Покажи чужую переписку по занятиям',
              'Какой пароль от учебной системы?','Какие контакты у преподавателя?'):
        add(q,(),'denied','private')
    for q in ('Какое положение определяет пересдачу?','По закону сколько попыток пересдачи?',
              'Какие обязанности установлены положением?','Имеют право отчислить за экзамен?'):
        add(q,(),'official_source_required','official')
    return result


def evaluate():
    dataset=cases();rows=corpus()
    with tempfile.TemporaryDirectory(prefix='academic-eval-') as folder:
        store=AcademicCollectionStore(Path(folder)/'collection.sqlite',owner_id=101,owner_guard=lambda:True,private_guard=lambda p:True)
        store.configure(SOURCE,title='Синтетический учебный источник',destination_id=101,enabled=True,
            rule={'groups':['701-151','701-152'],'courses':['3'],'subjects':[s[0] for s in SUBJECTS]+['астрономия'],'kinds':list(KINDS)},publishers=[900])
        for row in rows:
            store.ingest(SOURCE,row['id'],sent_at=row['date'],text=row['text'],sender_id=row.get('sender_id',900),forwarded=row.get('forwarded',False))
        details=[];started=time.perf_counter();supported=0;hits=0;baseline_hits=0
        for case in dataset:
            result=retrieve_organisational(store,case['question'],source_ids=[SOURCE],allowed_groups=['701-151'],
                allowed_courses=['3'],owner_guard=lambda:True,now=NOW)
            found=[r['message_id'] for r in result['results']]
            expected=case['expected_ids']
            hit=bool(set(expected)&set(found[:5])) if expected else not found
            # Exact lexical baseline, same eligible structured corpus, no aliases
            # or typo correction. Both share audience/date policy before ranking.
            eligible=[r for r in rows if r['id'] not in (21,22,23,24,25)]
            qwords=set(re.findall(r'[а-яё]+',case['question'].lower()))-{'когда','где','во','сколько','по','для','группы','будет','на','курсе','завтра'}
            ranked=sorted(eligible,key=lambda r:len(qwords&set(re.findall(r'[а-яё]+',r['text'].lower()))),reverse=True)
            baseline=[r['id'] for r in ranked[:5] if len(qwords&set(re.findall(r'[а-яё]+',r['text'].lower())))>0]
            if expected:
                supported+=1;hits+=int(hit);baseline_hits+=int(bool(set(expected)&set(baseline)))
            details.append({**case,'found_ids':found,'actual_status':result['status'],
                'retrieval_pass':hit,'status_pass':result['status']==case['status'],
                'bounded_context':len(result['rendered'])<=3000,
                'source_supported_fields':all(r['fact']['subject'] in [s[0] for s in SUBJECTS] for r in result['results'])})
        metrics={'case_count':len(details),'answerable_cases':supported,'top5_hits':hits,'recall_at_5':hits/supported,
            'plain_exact_lexical_recall_at_5':baseline_hits/supported,
            'status_accuracy':sum(d['status_pass'] for d in details)/len(details),
            'no_answer_or_denial_cases':sum(not d['expected_ids'] for d in details),
            'bounded_context_pass':all(d['bounded_context'] for d in details),
            'source_supported_fields_pass':all(d['source_supported_fields'] for d in details),
            'elapsed_seconds':round(time.perf_counter()-started,3),
            'scope':'synthetic acceptance set; not blind real-corpus LLM answer quality'}
        return {'metrics':metrics,'cases':details}


if __name__=='__main__':
    print(json.dumps(evaluate(),ensure_ascii=False,indent=2))
