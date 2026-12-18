"""Scan the verified source archive for explicit executed cluster labels and event keys."""
import collections, json, os, re, sys
import resume_fracture_reports as q
from resume_fracture_reports import source,store

PREFIX='stage-cluster-archive-audit/20261218/'
def put(key,obj):
    source.at(PREFIX,store.write,[(key,obj)])
    assert q.absolute(PREFIX+key)==obj

def run(group):
    plan=store.get('plan')
    docs=[r for r in q.load_group(group,plan['groups'][group]['parts']) if 'intervals' in r]
    docs.sort(key=lambda x:-len(x['stages']))
    manifests={m['source_sha256']:(k,m) for k,m in source.manifests(source.DEEP_PREFIX)}
    counts=collections.Counter()
    by_cluster=re.compile(r'\b(?:perf(?:oration)?\s+)?cl[uU]st[eE]r\s*(?:id|num(?:ber)?|no\.?|#|:)?\s*[-.:#]?\s*\d+\b|\b(?:cluster|clstr)\s*(?:no\.?|#|id|num(?:ber)?)\b',re.I)
    event=re.compile(r'(?:stage\s+number|montney\s+frac\s*#|service\s+order\s*#|zone\s+\d+|interval:\s*top|break\s*down\s*pressure|\bISIP\b|toe\s+port|DFIT|frac[- ]?hit|offset.{0,50}pressure|pressure.{0,50}offset)',re.I)
    for doc in docs:
        if q.paused():return
        h=doc['source_sha256'];key='receipt/'+h
        meta=q.absolute(PREFIX+key)
        if meta is None:
            ref,m=manifests[h]
            assert all(m[k]==doc[k] for k in ('modified','path','source_sha256','wa'))
            pages=source.cached_pages(dict(reuse_text_manifest=ref,expected_source_sha256=h))
            assert sorted(pages)==list(range(1,m['page_count']+1))
            pairs=collections.defaultdict(list)
            for r in doc['intervals']:pairs[q.pair(*r[3:5])].append(r)
            proof=[];tags=collections.Counter()
            for pg,(body,mode) in sorted(pages.items()):
                for line in body.splitlines():
                    if by_cluster.search(line):
                        kind='well_group_exclude' if re.search(r'well\s+cluster|cluster\s*\d+\s*\?.*?/',line,re.I) else 'explicit_label_review'
                    elif event.search(line):kind='operation_context'
                    else:continue
                    proof.append([pg,mode,kind,line[:520]]);tags[kind]+=1
                for stage,field,_,unit,line in source.reader.collect_page(body)[1]:
                    if field!='perforated_cluster_row' or unit!='mKB':continue
                    row=json.loads(line);matches=pairs.get(q.pair(row['top_mKB'],row['bottom_mKB']),[])
                    if len(matches)==1 and str(stage)==matches[0][2] and row['cluster']>0:
                        tags['paired_candidate']+=1
                        proof.append([pg,mode,'paired_candidate',line,matches[0][0]])
            parts=list(store.chunks(proof))
            for i,part in enumerate(parts):put('detail/'+h+'/'+str(i),dict(data=part))
            meta=dict(source_sha256=h,wa=doc['wa'],source_ref=ref,modified=doc['modified'],pages=len(pages),
                      counts=dict(tags),parts=len(parts),intervals=len(doc['intervals']),stage_rows=len(doc['stages']),
                      checked_at=source.now(),original_values_replaced=False,requires_review=True)
            put(key,meta)
        counts.update(meta['counts']);counts['reports']+=1
        for k in ('pages','intervals','stage_rows'):counts[k]+=meta[k]
        put('progress/'+str(group),dict(expected=len(docs),counts=dict(counts),run=os.environ['GITHUB_RUN_ID'],checked_at=source.now()))
    print('Full archived sources checked:',counts['reports'])
if __name__=='__main__':run(int(sys.argv[1]))
