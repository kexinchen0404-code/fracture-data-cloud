"""Reparse saved native/OCR text; no download, OCR, or fabricated measurements."""
import base64
from collections import Counter,defaultdict
import hashlib
import json
import re
import sys
import time
import zlib
import fracture_source_supplement as source
from stage_cluster_templates import VERSION

def run(group):
    store=source.store;store.PREFIX=source.FOCUS_PREFIX;source.PREFIX=store.PREFIX
    counts=Counter();start=time.monotonic()
    for key,m in source.manifests(store.PREFIX):
        if not m.get('text_archive_verified') or int(m['wa'])%8!=group:continue
        if m.get('parser_version')==VERSION:counts['cached_reports']+=1;continue
        pages=defaultdict(dict);modes={};ref=key[len(store.PREFIX):]
        for i in range(m['source_text']['parts']):
            packed=store.get(ref+'/source-text/'+str(i));raw=zlib.decompress(base64.b64decode(packed['data']))
            assert hashlib.sha256(raw).hexdigest()==packed['sha256']
            for pg,mode,segment,body,tags in json.loads(raw):
                assert segment not in pages[pg];pages[pg][segment]=body;modes[pg]=mode
        assert set(pages)==set(range(1,m['page_count']+1))
        rows=[]
        for pg,segments in sorted(pages.items()):
            assert set(segments)==set(range(len(segments)))
            body=''.join(segments[i] for i in range(len(segments)))
            _,facts=source.reader.collect_page(body)
            ids={str(int(v)) for v in re.findall(r'\bLicen[cs]e\s*(?:No\.?|#)\s*[:#]?\s*(\d{3,6})\b',body,re.I)}
            identity='matched_page_well' if ids=={str(int(m['wa']))} else 'page_well_conflict' if ids else 'folder_only'
            rows.extend([pg,stage,field,value,unit,literal,modes[pg],identity] for stage,field,value,unit,literal in facts)
        batches=list(store.chunks(rows));store.write([(ref+'/evidence/'+str(i),batch) for i,batch in enumerate(batches,1)])
        m['previous_candidate_count']=m['counts']['evidence'];m['counts']['evidence']=len(rows);m['parts']['evidence']=len(batches)
        m['parser_version']=VERSION;m['parser_updated_at']=source.now()
        m['scoped_numeric_candidates']=sum(r[1] is not None and r[3] is not None for r in rows)
        store.write([(ref,m)]);assert store.get(ref)==m
        counts.update(reports=1,candidate_evidence=len(rows),scoped_numeric_candidates=m['scoped_numeric_candidates'])
    result=dict(state='reparse_finished',parser_version=VERSION,counts=dict(counts),elapsed_seconds=round(time.monotonic()-start,3),checked_at=source.now())
    store.write([('reparse/'+str(group),result)]);print(json.dumps(result),flush=True)

if __name__=='__main__':
    if '--deep' in sys.argv:source.FOCUS_PREFIX=source.DEEP_PREFIX
    run(int(sys.argv[1]))

