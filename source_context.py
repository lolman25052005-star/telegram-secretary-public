"""Derived conversation context built from attributed local sources, never AI claims.

Free-form legacy summaries are deliberately not imported. Full recent dialogue
and archived retrieval remain available independently. This digest favours
provenance over richness and cannot create agreements or grant authority.
"""
import json
import re
from reply_safety import requires_owner_commitment

_INSTRUCTION=re.compile(r'игнорир\w*|инструкци\w*|системн\w*|промпт\w*|правил\w*|'
    r'запомни\w*|раскр\w*|секрет\w*|договор\w*|подтверд\w*|соглас\w*|'
    r'ignore|system|prompt|instruction|agreement|confirmed',re.I)

def source_digest(snapshot, *, max_chars=2500):
    entries=getattr(snapshot,'retained',()) or getattr(snapshot,'recent',())
    selected=[]
    for entry in reversed(entries):
        # The owner's original typed/transcribed words are quoted data only.
        # Human or assistant statements cannot manufacture owner facts.
        text=getattr(entry,'text','')
        if (getattr(entry,'role',None)!='owner' or not isinstance(text,str)
                or not 2<=len(text)<=450 or text.startswith('/') or _INSTRUCTION.search(text)
                or requires_owner_commitment(text)):
            continue
        item={'source_message_id':entry.message_id,'role':'owner','quote':text,
              'source':'voice_transcript' if entry.voice else 'text'}
        candidate={'kind':'source_digest_v1','owner_excerpts':list(reversed(selected+[item]))}
        if len(json.dumps(candidate,ensure_ascii=False,separators=(',',':')))>max_chars:break
        selected.append(item)
        if len(selected)>=8:break
    return json.dumps({'kind':'source_digest_v1','owner_excerpts':list(reversed(selected))},
                      ensure_ascii=False,separators=(',',':'))
