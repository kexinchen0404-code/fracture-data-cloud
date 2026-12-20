"""Process only outstanding image pages in a frozen set of authenticated receipts."""
import collections, os, re, tempfile
from pathlib import Path
import recheck_depth_sources as scan
from recheck_depth_sources import q, source, store, fitz, read, put, save, SUP

def run():
    if q.paused():return
    shard=os.environ.get('REVIEW_PART','')
    if shard and not shard.isdigit():raise ValueError('Invalid shard')
    prefix='parts/'+shard+'/' if shard else ''
    spec=read(prefix+'scan-followup-v1')
    scan.interest=re.compile(scan.interest.pattern+r'|\bFDI\b|frac[- ]?hit|fracture[- ]driven|interwell|offset.{0,55}press|press.{0,55}offset|injectiv|stimulat|\bHCR\b|\bDFIT\b|\bclu[s5]t[e3]r|breakdown pressure|\bperfs?\b',re.I)
    plan=store.get('plan');wells=collections.defaultdict(list)
    for i,g in enumerate(plan['groups']):
        for doc in q.load_group(i,g['parts']):
            if 'intervals' in doc:wells[doc['wa']].append(doc)
    client=None;folders={};seen=set();failed=[];counts=collections.Counter()
    for aliases in spec['receipt_groups']:
        if q.paused():return
        try:
            d=q.absolute(SUP+aliases[0]);h=d['source_sha256']
            assert h not in seen and d['wa'] in wells and d['modes']['scan_pending']>0
            seen.add(h)
            for alias in aliases[1:]:
                other=q.absolute(SUP+alias)
                assert (other['source_sha256'],other['wa'],other['modes'])==(h,d['wa'],d['modes'])
            key='followup/'+h;meta=read(key)
            if not meta:
                if not client:
                    client=source.BCERClient(delay=1.6);client.login()
                folder=d['path'].rsplit('/',1)[0]
                if folder not in folders:folders[folder]={r['full_path']:r for r in client.list_folder(folder)}
                r=folders[folder][d['path']]
                assert client.iso_date(r['LastModified'])==d['modified']
                with tempfile.TemporaryDirectory() as tmp:
                    path=Path(tmp)/'supplement.pdf'
                    assert client.download(r,path)['sha256']==h
                    with fitz.open(path) as pdf:
                        assert len(pdf)==d['pages']
                        target=[p.number+1 for p in pdf if len(re.sub(r'\s+','',p.get_text('text',sort=True)))<40]
                        assert len(target)==d['modes']['scan_pending']
                        findings,clusters=scan.process(d,pdf,wells[d['wa']],target,True)
                parts=save('followup-proof/'+h,findings)
                meta=dict(wa=d['wa'],path=d['path'],modified=d['modified'],source_sha256=h,receipt_ids=aliases,
                          pages=target,low_text_pages=[v[0] for v in findings if v[5]<20],
                          read_errors=[v[0] for v in findings if len(v[7])!=64],
                          cue_pages=[v[0] for v in findings if v[6]],proof_hashes=parts,cluster_candidates=clusters,
                          checked_at=source.now(),original_values_replaced=False)
                put(key,meta)
            assert meta['receipt_ids']==aliases and meta['source_sha256']==h
            counts.update(unique_reports=1,path_reports=len(aliases),unique_pages=len(meta['pages']),
                          path_pages=len(meta['pages'])*len(aliases),low_text=len(meta['low_text_pages']),
                          errors=len(meta['read_errors']),cue_pages=len(meta['cue_pages']),candidates=len(meta['cluster_candidates']))
        except Exception as exc:
            failed.append([aliases[0],type(exc).__name__])
            if client is not None and not folders:client=None
        put(prefix+'followup-progress',dict(counts=dict(counts),failed=failed,run=os.environ['GITHUB_RUN_ID'],at=source.now()))
        if len(failed)>3 and not counts:break
    put(prefix+'followup-summary',dict(counts=dict(counts),failed=failed,run=os.environ['GITHUB_RUN_ID'],at=source.now()))
    if failed or counts['unique_pages']!=spec['expected_physical_pages'] or counts['path_pages']!=spec['expected_path_pages'] or counts['errors']:raise SystemExit(2)
if __name__=='__main__':run()
