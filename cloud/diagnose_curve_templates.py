"""Keep bounded template diagnostics in the private catalog, not public logs."""
from collections import Counter
import argparse
import json
from pathlib import Path
import tempfile

import pdfplumber
from bcer_client import BCERClient
from bcer_vectors import calibrate
import private_report_store as store

store.PREFIX='curves/20261202/'


def run(index):
    entry=store.get('plan')['reports'][index]
    prior=store.get('report/'+entry['sha256']) or {}
    pages=[]
    for reason in ('legend_not_confirmed','ambiguous_chart_stage'):
        match=next((e['page'] for e in prior.get('errors',[]) if e['reason']==reason),None)
        if match is not None:pages.append(match)
    pages=sorted(set(pages or entry['pages'][:2]))
    client=BCERClient();client.login()
    record=next(r for r in client.list_folder(entry['path'].rsplit('/',1)[0]) if r['full_path']==entry['path'])
    if client.iso_date(record['LastModified'])!=entry['modified']:raise ValueError('source_revision_changed')
    with tempfile.TemporaryDirectory() as scratch:
        path=Path(scratch)/'report.pdf'
        if client.download(record,path)['sha256']!=entry['sha256']:raise ValueError('source_hash_changed')
        with pdfplumber.open(path,pages=pages) as pdf:
            for page in pdf.pages:
                words=page.extract_words(extra_attrs=['non_stroking_color'])
                diag=dict(wa=entry['wa'],source_sha256=entry['sha256'],page=page.page_number,
                          body_head=(page.extract_text() or '')[:4000],
                          words=[[w['text'],round(w['x0'],3),round(w['top'],3),round(w['x1'],3),round(w['bottom'],3),w.get('non_stroking_color')] for w in words[:400]],
                          curve_colors=dict(Counter(str(c.get('stroking_color')) for c in page.curves)),
                          embedded_images=[dict(x0=im['x0'],top=im['top'],x1=im['x1'],bottom=im['bottom'],source_pixels=im.get('srcsize'),bits=im.get('bits')) for im in page.images],
                          long_axis_lines=[[round(l['x0'],3),round(l['top'],3),round(l['x1'],3),round(l['bottom'],3),l.get('stroking_color')] for l in page.lines if l['height']>150 and l['width']<.02][:12])
                try:diag['calibration']=calibrate(page)
                except (ValueError,KeyError,IndexError,TypeError,ZeroDivisionError) as exc:diag['calibration_error']=type(exc).__name__+': '+str(exc)[:120]
                store.write([('diagnostic/'+entry['sha256']+'/'+str(page.page_number),diag)])
                page.close()
    print(json.dumps({'diagnostic_pages_saved':len(pages)}))


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--index',type=int,required=True);run(p.parse_args().index)