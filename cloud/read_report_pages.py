"""Extract source-labelled page evidence from all assigned current completion reports."""
import argparse
import csv
import gzip
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone

from bcer_bulk import REPORT, parameter_candidates, revision, stage_label, vector_features
from bcer_client import BCERClient, SourceError
from perforation_clusters import BLOCK as NUMBERED_PERFORATION_BLOCK
from stage_cluster_templates import regions as stage_regions, extra_fields as stage_extra_fields, executed_intervals
import private_report_store as store

STAGE = re.compile(r"\b(?:frac(?:ture)?\s+stage|stage\s*#|interval\s*#)\s*[:#-]?\s*(\d+(?:\.\d+)?)\b",re.I)
CLUSTER = re.compile(r"\b(?:perforated\s+(\d+)\s*/\s*(\d+)\s+proposed\s+clusters|(?:number\s+of\s+(?:perforation\s+)?clusters|cluster\s+count)\s*[:=]\s*(\d+))\b",re.I)
PERF = re.compile(r"^\s*(\d+/\d+/\d{2,4})\s+Perforated\s+(\d+(?:\.\d+)?)\s+(\d+)\s+([\d,.]+)\s+([\d,.]+)\s+(.+?)\s*$",re.I)
EVIDENCE = re.compile(r"frac[- ]?hit|fracture[- ]driven|offset.{0,55}pressure|pressure.{0,55}offset|\b(?:upper|middle|lower)\s+montney\b|liquid\s+nitrogen|\b(?:nitrogen|carbon dioxide|CO2|N2)\b.{0,35}(?:pumped|injected|m[³3])",re.I)
CHART = re.compile(r"entire\s+treatment|treatment\s+(?:plot|chart|part\s+[ab])|pressure\s+(?:vs\.?|versus)\s+time",re.I)


def collect_page(body):
    stages=set(STAGE.findall(body))
    st=next(iter(stages)) if len(stages)==1 else stage_label(body) if not stages else None
    records=[]
    scoped=stage_regions(body)
    for stage,region in scoped if scoped is not None else [(st,body)]:
        for key,val,unit,raw in parameter_candidates(region):
            records.append((stage,key,val,unit,raw))
        if scoped is not None and stage is not None:
            records.extend((stage,key,val,unit,raw) for key,val,unit,raw in stage_extra_fields(region))
    for line in body.splitlines():
        for m in CLUSTER.finditer(line):
            records.append((st,"executed_cluster_count" if m[1] else "labelled_cluster_count",int(m[1] or m[3]),"clusters",line.strip()[:460]))
        if EVIDENCE.search(line):
            records.append((st,"formation_interaction_or_fluid_text",None,None,line.strip()[:600]))
    if re.search(r"Interval Number\s+Cluster #\s+Top Depth \(mKB\)\s+Btm(?: Depth)? \(mKB\)",body,re.I):
        for line in body.splitlines():
            m=PERF.match(line)
            if m:
                top,btm=(float(v.replace(",","")) for v in m.group(4,5))
                evidence=dict(date=m[1],cluster=int(m[3]),top_mKB=top,bottom_mKB=btm,gun_fields=m[6])
                records.append((m[2],"perforated_cluster_row",None,"mKB",json.dumps(evidence,ensure_ascii=False)))
    # Reuse the existing key/value adapter for explicitly executed numbered clusters.
    seen={(stage,json.loads(raw)['date'],json.loads(raw)['cluster'],json.loads(raw)['top_mKB'],json.loads(raw)['bottom_mKB'])
          for stage,field,value,unit,raw in records if field=='perforated_cluster_row'}
    for date,stage,cluster,top,bottom in NUMBERED_PERFORATION_BLOCK.findall(body):
        a,b=(float(v.replace(',','')) for v in (top,bottom));cid=int(cluster)
        key=(stage,date,cid,a,b)
        if 0<a<b and int(stage)>0 and cid>0 and key not in seen:
            records.append((stage,'perforated_cluster_row',None,'mKB',json.dumps(dict(date=date,cluster=cid,top_mKB=a,bottom_mKB=b,gun_fields=None),ensure_ascii=False)))
            seen.add(key)
    for stage,evidence in executed_intervals(body):
        records.append((stage,'executed_perforation_interval_row',None,'mKB',json.dumps(evidence,ensure_ascii=False)))
    return st,records


def ocr(page):
    import pymupdf as fitz
    sample=page.get_pixmap(matrix=fitz.Matrix(.65,.65),colorspace=fitz.csGRAY,alpha=False)
    if min(sample.samples,default=255)>=250:
        return "", "blank_render"
    pix=page.get_pixmap(dpi=250,colorspace=fitz.csGRAY,alpha=False)
    proc=subprocess.run(["tesseract","stdin","stdout","-l","eng","--psm","3"],input=pix.tobytes("png"),capture_output=True,timeout=120)
    if proc.returncode:
        raise ValueError("ocr_failed")
    return proc.stdout.decode("utf8","replace"),"ocr"


PDFIUM_RENDER = """
import sys
import pypdfium2 as pdfium
with pdfium.PdfDocument(sys.argv[1]) as doc:
    if len(doc) != int(sys.argv[3]):
        raise ValueError('page_count_disagreement')
    page = doc[int(sys.argv[2])-1]
    try:
        width, height = page.get_size()
        if width <= 0 or height <= 0 or width*height*(180/72)**2 > 60000000:
            raise ValueError('page_render_size_limit')
        bitmap = page.render(scale=180/72, grayscale=True)
        try:
            bitmap.to_pil().save(sys.argv[4])
        finally:
            bitmap.close()
    finally:
        page.close()
"""


def fallback_ocr(path, page_number, expected_pages):
    # A malformed MuPDF graphic or a slow 250-dpi page need not lose the report.
    with tempfile.TemporaryDirectory() as folder:
        target=Path(folder)/"page"
        renderer='poppler'
        try:
            render=subprocess.run(["pdftoppm","-f",str(page_number),"-l",str(page_number),"-r","180","-gray","-singlefile","-png",str(path),str(target)],capture_output=True,timeout=120)
        except subprocess.TimeoutExpired:
            render=None
        if render is None or render.returncode:
            # An isolated alternate renderer cannot hang the complete report job.
            renderer='pdfium'
            render=subprocess.run([sys.executable,'-c',PDFIUM_RENDER,str(path),str(page_number),str(expected_pages),str(target.with_suffix('.png'))],capture_output=True,timeout=120)
            if render.returncode:raise ValueError("fallback_page_render_failed")
        proc=subprocess.run(["tesseract",str(target.with_suffix('.png')),"stdout","-l","eng","--psm","3"],capture_output=True,timeout=120)
        if proc.returncode:raise ValueError("fallback_page_ocr_failed")
        return proc.stdout.decode("utf8","replace"),"ocr",renderer


def read_pdf(db,wa,record,client,path,page_sink=None,native_only=False,selected_ocr_pages=None,extract_vectors=True,cached_pages=None,cached_source_sha=None):
    import pymupdf
    receipt=client.download(record,path)
    if cached_pages and receipt['sha256']!=cached_source_sha:raise ValueError('source_hash_changed')
    if receipt["sha256"] in BLOCKED:
        return receipt["sha256"],0,"known_damaged_source"
    failed_pages=0
    pending_ocr=0
    with pymupdf.open(path) as pdf:
        if not len(pdf) or pdf.needs_pass:
            raise ValueError("unreadable_page_tree")
        for pg in range(1,len(pdf)+1):
            try:
                if cached_pages and pg in cached_pages:
                    body,source=cached_pages[pg]
                else:
                    page=pdf[pg-1]
                    body=page.get_text("text",sort=True)
                    # Poppler layout keeps the columns of executed perforation tables.
                    if re.search(r"Cluster\s*#|Perforated\s+\d",body,re.I):
                        layout=subprocess.run(["pdftotext","-f",str(pg),"-l",str(pg),"-layout","-enc","UTF-8",str(path),"-"],capture_output=True,timeout=90)
                        if not layout.returncode:
                            body=layout.stdout.decode("utf8","replace")
                    source="native_text"
                    if len(re.sub(r"\s","",body))<40:
                        if native_only or (selected_ocr_pages is not None and pg not in selected_ocr_pages):
                            body,source='', 'ocr_pending'
                            pending_ocr+=1
                        else:
                            body,source=ocr(page)
            except Exception as exc:
                if not isinstance(exc,(RuntimeError,ValueError,subprocess.TimeoutExpired)) and not type(exc).__name__.startswith('FzError'):
                    raise
                if native_only:
                    failed_pages+=1
                    db.execute("insert into pages values(?,?,?,?,?)",(record['full_path'],pg,'read_failed',0,'native_read_failed:'+type(exc).__name__))
                    if page_sink:page_sink(pg,'read_failed','')
                    continue
                try:
                    body,source,renderer=fallback_ocr(path,pg,len(pdf))
                except (RuntimeError,ValueError,subprocess.TimeoutExpired) as page_error:
                    failed_pages+=1
                    # An unreadable page is explicit missing evidence, never zero data.
                    db.execute("insert into pages values(?,?,?,?,?)",(record['full_path'],pg,'read_failed',0,'page_read_failed:'+type(page_error).__name__))
                    if page_sink:page_sink(pg,'read_failed','')
                    continue
                store.write([('page-recovery/'+receipt['sha256']+'/'+str(pg),dict(wa=wa,page=pg,source_sha256=receipt['sha256'],renderer=renderer,chars=len(body.strip()),state='page_read_report_completion_separate'))])
            if page_sink:page_sink(pg,source,body)
            st,facts=collect_page(body)
            ids={str(int(v)) for v in re.findall(r"\bLicen[cs]e\s*(?:No\.?|#)\s*[:#]?\s*(\d{3,6})\b",body,re.I)}
            identity="matched_page_well" if ids=={str(int(wa))} else "page_well_conflict" if ids else "folder_only"
            url=record["full_path"]
            db.executemany("insert into evidence values(?,?,?,?,?,?,?,?,?)",[(url,pg,stage,k,v,unit,raw,source,identity) for stage,k,v,unit,raw in facts])
            chart=None
            if CHART.search(body):
                chart="chart_requires_calibration"
                if extract_vectors and not native_only and source=="native_text" and st and identity=="matched_page_well":
                    try:
                        pts=vector_features(path,pg,body)
                    except (ValueError,KeyError,IndexError,TypeError):
                        pts=[]
                    if pts:
                        chart="vector_features_extracted"
                        db.executemany("insert into points values(?,?,?,?)",[(url,pg,st,json.dumps(p)) for p in pts])
            db.execute("insert into pages values(?,?,?,?,?)",(url,pg,source,len(body.strip()),chart))
    state='processed' if not failed_pages else 'unreadable_all_pages' if failed_pages==pg else 'processed_with_page_gaps'
    if pending_ocr:state='native_text_screened_with_ocr_pending'
    return receipt["sha256"],pg,state


# These exact source bytes have already been unsuccessfully recovered by
# PDFium, MuPDF, Poppler, pypdf and qpdf. A replacement hash is processed normally.
BLOCKED=set()


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--group",type=int,required=True)
    p.add_argument("--queue",default="wells.csv.gz")
    p.add_argument("--database",default="pages.sqlite")
    p.add_argument("--seconds",type=int,default=17300)
    p.add_argument("--probe",action="store_true")
    args=p.parse_args()
    config=store.get("scope")
    if not config:raise ValueError("Missing source exception manifest")
    BLOCKED.update(config["held_sha256"])
    retired=set(config["superseded_paths"])
    if args.probe:
        work=[config["probe"]]
    else:
        work=[dict(path=path,wa=wa) for path,wa in store.get("queue/"+str(args.group))]
    if not work:raise ValueError("empty group")
    db=sqlite3.connect(args.database)
    db.executescript("""create table if not exists wells(path text primary key, state text);
    create table if not exists reports(path text primary key,wa text,mtime text,sha text,pages integer,state text);
    create table if not exists pages(path text,page integer,source text,chars integer,chart text);
    create table if not exists evidence(path text,page integer,stage text,field text,value real,unit text,literal text,source text,identity text);
    create table if not exists points(path text,page integer,stage text,point text);
    create index if not exists pages_path on pages(path);
    create index if not exists evidence_path on evidence(path);
    create index if not exists points_path on points(path);
    """)
    client=BCERClient()
    client.login()
    start=time.monotonic()
    total=0
    summaries=[]
    for row in work:
        if time.monotonic()-start>=args.seconds:break
        folder,wa=row["path"],row["wa"]
        well_key="well/"+wa
        existing=store.get(well_key) if not args.probe else None
        if existing and existing["state"]=="complete" and existing["folder"]==folder:
            confirmed=[]
            for ref,state in existing["reports"]:
                saved=store.get(ref)
                if not saved or saved["state"]!=state:break
                confirmed.append(saved)
            if len(confirmed)==len(existing["reports"]):
                with db:
                    db.execute("insert or replace into wells values(?,?)",(folder,"complete"))
                    for saved in confirmed:
                        db.execute("insert or replace into reports values(?,?,?,?,?,?)",(saved["path"],wa,saved["modified"],saved["source_sha256"],saved["page_count"],saved["state"]))
                summaries.extend(confirmed)
                continue
        versions=defaultdict(list)
        for f in client.list_folder(folder):
            if not f.get("IsFolder") and f["Name"].lower().endswith(".pdf") and REPORT.search(f["Name"]):
                if f["full_path"] in retired and client.iso_date(f["LastModified"])==config["superseded_paths"][f["full_path"]]:continue
                family,key=revision(f)
                family=re.sub(r"(?:[ _-]+RESUBMIT(?:TED)?|(?<=\d)V\d+)(?=\.PDF$)","",family)
                versions[family].append((key[0],f))
        current={f["full_path"] for items in versions.values() for key,f in items if key==max(k for k,_ in items)}
        with db:
            for (previous,) in db.execute("select path from reports where wa=?",(wa,)).fetchall():
                if previous not in current:
                    for table in ("evidence","points","pages","reports"):
                        db.execute("delete from "+table+" where path=?",(previous,))
        finished=True
        file_refs=[]
        for family,items in sorted(versions.items()):
            if time.monotonic()-start>=args.seconds:
                finished=False
                break
            latest=max(key for key,f in items)
            for key,f in items:
                if key!=latest:continue
                if args.probe and f["Name"]!=row["file"]:continue
                path=f["full_path"];mtime=client.iso_date(f["LastModified"])
                ref=store.version(f,client)
                if sum(k==latest for k,_ in items)==1:
                    saved=store.get(ref)
                    if saved and saved["state"] in ("processed","processed_with_page_gaps","known_damaged_source"):
                        with db:db.execute("insert or replace into reports values(?,?,?,?,?,?)",(path,wa,mtime,saved["source_sha256"],saved["page_count"],saved["state"]))
                        file_refs.append([ref,saved["state"]]);summaries.append(saved);continue
                prior=db.execute("select mtime,state from reports where path=?",(path,)).fetchone()
                if prior and prior[0]==mtime and prior[1] in ("processed","processed_with_page_gaps","known_damaged_source","revision_tie"):
                    # A local receipt alone does not establish a successful remote write.
                    saved=store.get(ref)
                    if saved and saved["state"]==prior[1]:
                        file_refs.append([ref,saved["state"]]);summaries.append(saved);continue
                if sum(k==latest for k,_ in items)>1:
                    with db:
                        for table in ("evidence","points","pages"):
                            db.execute("delete from "+table+" where path=?",(path,))
                        db.execute("insert or replace into reports values(?,?,?,?,?,?)",(path,wa,mtime,None,None,"revision_tie"))
                    summaries.append(store.save_report(db,f,client,wa,None,0,"revision_tie"))
                    file_refs.append([ref,"revision_tie"])
                    continue
                try:
                    with db,tempfile.TemporaryDirectory() as scratch:
                        for table in ("pages","evidence","points"):
                            db.execute("delete from "+table+" where path=?",(path,))
                        digest,n,state=read_pdf(db,wa,f,client,Path(scratch)/"report.pdf")
                        db.execute("insert or replace into reports values(?,?,?,?,?,?)",(path,wa,mtime,digest,n,state))
                except Exception as exc:
                    finished=False
                    # Keep retry diagnostics private; never log URLs, cookies or credentials.
                    reason=str(exc) if isinstance(exc,SourceError) else str(exc) if str(exc) in ('unreadable_page_tree','ocr_failed','fallback_page_render_failed','fallback_page_ocr_failed') else type(exc).__name__
                    store.write([('error/'+ref.split('/')[-1],dict(wa=wa,path=path,modified=mtime,expected_bytes=f.get('Size'),error_class=type(exc).__name__,reason=reason,checked_at=datetime.now(timezone.utc).isoformat()))])
                    with db:
                        for table in ("evidence","points","pages"):
                            db.execute("delete from "+table+" where path=?",(path,))
                        db.execute("insert or replace into reports values(?,?,?,?,?,?)",(path,wa,mtime,None,None,"retry_"+type(exc).__name__))
                    file_refs.append([ref,"retry_"+type(exc).__name__])
                else:
                    summaries.append(store.save_report(db,f,client,wa,digest,n,state))
                    file_refs.append([ref,state])
                    if state=='unreadable_all_pages':finished=False
                total+=1
                if total%20==0:print("Reports attempted",total,flush=True)
        with db:db.execute("insert or replace into wells values(?,?)",(folder,"complete" if finished else "incomplete"))
        if args.probe:
            if len(file_refs)!=1 or file_refs[0][1]!="processed":raise RuntimeError("Real report probe incomplete")
            real=store.get(file_refs[0][0])
            if real["source_sha256"]!=row["sha256"] or not real["counts"]["evidence"]:raise ValueError("Source identity or measurement verification failed")
            store.write([("verified-first-report",real)])
        else:
            store.write([(well_key,dict(wa=wa,folder=folder,state="complete" if finished else "incomplete",reports=file_refs,source_gap_reports=[ref for ref,state in file_refs if state in ('processed_with_page_gaps','unreadable_all_pages','known_damaged_source')],checked_at=datetime.now(timezone.utc).isoformat()))])
    complete=db.execute("select count(*) from wells where state='complete'").fetchone()[0]
    summary=dict(group=args.group,queued_wells=len(work),checked_wells=complete,report_states=dict(db.execute("select state,count(*) from reports group by state")),page_states_this_job=dict(db.execute("select source,count(*) from pages group by source")),evidence_this_job=db.execute("select count(*) from evidence").fetchone()[0],reports_confirmed_this_pass=len(summaries),evidence_confirmed_this_pass=sum(r["counts"]["evidence"] for r in summaries),scope="page extraction receipts; parameter identity and chart calibration may still require review")
    summary['source_gap_reports']=sum(r['state'] in ('processed_with_page_gaps','unreadable_all_pages','known_damaged_source') for r in summaries)
    summary['unreadable_pages']=sum(r.get('failed_page_count',0) for r in summaries)
    summary['wells_with_source_gaps']=len({r['wa'] for r in summaries if r['state'] in ('processed_with_page_gaps','unreadable_all_pages','known_damaged_source')})
    db.close()
    Path("group-summary.json").write_text(json.dumps(summary))
    print("GROUP_SUMMARY",json.dumps(summary),flush=True)
    if not args.probe:
        store.write([("progress/"+str(args.group),summary)])
        if complete!=len(work):raise SystemExit(2)


if __name__=="__main__":main()

