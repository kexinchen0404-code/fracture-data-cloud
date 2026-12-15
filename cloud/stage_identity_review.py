"""Source-only association review. Never infer a stage from numeric similarity."""
from decimal import Decimal
import re

VERSION='stage-identity-20261213-v3'
PERMIT=re.compile(r'\bWell\s+Permit\s+No\.?\s*[:#]?\s*(\d{3,6})\b',re.I)
LICENSE=re.compile(r'\bLicen[cs]e\s*(?:No\.?|#)\s*[:#]?\s*(\d{3,6})\b',re.I)
HEADER=re.compile(r'(?<![A-Za-z])Stage\s+Number\s*(?:\([^)]*\))?[^\S\r\n]*([^\n]*)',re.I)
DEPTH=r'(\d+(?:,\d{3})*(?:\.\d+)?)'
SPAN=re.compile(r'(?im)\bInterval:\s*top\s+(?:n|and|&)\s+bottom\s+Perf\s*'+DEPTH+r'\s*m\s*(?:to\s*)?'+DEPTH+r'\s*m\b')
STOP=re.compile(r'(?im)^.*(?:complete\s+post.?frac|logged\s+CCL.*perforated|perform\s+post.?frac|end\s+of\s+report|Continue\s+frac\s+operations).*$')


def interval_key(match):
    return tuple(sorted(Decimal(v.replace(',','')) for v in match.groups()[-2:]))


def explicit_interval_stage(body,literal,cover):
    """Use a unique, same-block label or exact pair of report interval endpoints."""
    positions=[m.start() for m in re.finditer(re.escape(literal.strip()),body)] if literal.strip() else []
    if len(positions)!=1:return None,None
    pos=positions[0]
    spans=list(SPAN.finditer(body))
    leading=[m for m in spans if m.end()<=pos]
    if leading:
        span=leading[-1]
        block=body[span.end():pos]
        if len(block)<1700 and not STOP.search(block) and not HEADER.search(block):
            zone=re.search(r'Number of perf clusters\s*/\s*total perfs\s+Zone\s+(\d+[A-Z]?)\b',block,re.I)
            if zone:
                preceding=body[max(0,span.start()-1800):span.start()].replace('|',' ')
                perf_labels=set(re.findall(r'perforated\s+the\s+following\s+intervals\s+for\s+(?:Montney\s+)?frac\s*#\s*(\d+[A-Z]?)\b',preceding,re.I))
                if not perf_labels or perf_labels=={zone[1].upper()}:
                    return zone[1].upper(),span[0]+' | '+zone[0]
                return None,'冲突：射孔叙述 '+', '.join(sorted(perf_labels))+' | '+zone[0]
            table=re.search(r'Intervals\s+Worked\s*\(mKB\)[\s\S]{0,2200}?(?=Reason\s+for\s+Work|Each of the following)',cover,re.I)
            if table and re.search(r'(?:Stage|Treatment)\s*#.*(?:Top|Base)',table[0],re.I):
                matches=[m for m in re.finditer(r'(?m)^\s*(\d+)\s+'+DEPTH+r'\s+'+DEPTH+r'[. \t]*$',table[0])
                         if interval_key(m)==interval_key(span)]
                if len(matches)==1:
                    return matches[0][1],span[0]+' | PDF p.1: '+matches[0][0].strip()
    for header in HEADER.finditer(body):
        zone=re.search(r'\bZone\s+(\d+[A-Z])\b',header[1],re.I)
        if not zone or header.end()>pos:continue
        block=body[header.end():pos]
        if len(block)<1600 and re.search(r'\bInterval\s*\(sleeve top depth\)',block,re.I) and not STOP.search(block) and not HEADER.search(block):
            return zone[1].upper(),header[0]
    return None,None

def identity(body,wa,cover):
    matches=list(PERMIT.finditer(body))+list(LICENSE.finditer(body))
    ids={str(int(m[1])) for m in matches}
    if ids:
        return ('matched_page_well' if ids=={str(wa)} else 'page_well_conflict',None,' | '.join(m[0] for m in matches))
    if cover=={str(wa)}:
        return 'matched_report_cover_ocr',1,'封面 Well Permit No. 与井目录相同；只核对报告归属，未声称本页直接记载井号'
    return 'folder_only',None,'缺少可核对的页内井号及唯一封面许可证号'

def stage_for_literal(body,literal):
    hits=list(HEADER.finditer(body));choices=[]
    positions=[m.start() for m in re.finditer(re.escape(literal),body)]
    if not positions:return None,'unmatched_literal',None
    for i,h in enumerate(hits):
        tail=h[1].strip();stage=None
        if re.search(r'\d+\s*[-/]\s*DFIT',tail,re.I):continue
        named=re.search(r'(?:Zone\s*|#\s*)(\d+)(?=\b|[A-Z]\d{2}-)',tail,re.I)
        plain=re.match(r'^(\d+)\s*[,|;]?\s*$',tail)
        if named:stage=str(int(named[1]))
        elif plain:stage=str(int(plain[1]))
        if stage is None:continue
        end=hits[i+1].start() if i+1<len(hits) else len(body)
        region=body[h.start():end]
        # Restrict to a fracture operation summary, not a pump-step table.
        if not re.search(r'Interval\s*[:(]|[Nn]?umber\s+of\s+perf\s+clusters',region,re.I):continue
        if not re.search(r'ISIP|treating\s+pressure|slurry\s+rate|Breakdown\s+Pressure|Number\s+of\s+perf\s+clusters',region,re.I):continue
        if any(h.start()<=pos<end for pos in positions):choices.append((stage,h[0]))
    distinct={s for s,h in choices}
    if len(distinct)==1 and len(positions)==1:return next(iter(distinct)),'explicit_stage_summary',' | '.join(dict.fromkeys(h for s,h in choices))
    if len(distinct)==1:return None,'repeated_literal_requires_position_review',None
    if len(distinct)>1:return None,'ambiguous_multiple_stage_summaries',' | '.join(h for s,h in choices)
    # A diagnostic test is a phase, not an invented production-fracture stage.
    if re.search(r'\bDFIT\b',body,re.I) and not hits and not re.search(r'\b(?:frac|stage)\s*#\s*\d',body,re.I):
        return None,'dfit_context_requires_event_review','DFIT出现在本页，未据此填入数字段号'
    return None,'no_explicit_stage_for_this_value',None


def phase_context(body,literal):
    """Retain nearby operational evidence; a cue is not an inferred stage."""
    positions=[m.start() for m in re.finditer(re.escape(literal),body)]
    if len(positions)!=1:return '文字重复或未对应，工况待核',None
    pos=positions[0];window=body[max(0,pos-1100):pos+len(literal)+90]
    cues=[]
    patterns=[('DFIT诊断注入上下文',r'.{0,65}\bDFIT\b.{0,120}'),
              ('酸液或HCR处理上下文',r'.{0,65}(?:squeeze\s+(?:acid|HCR)|pump\w*.{0,50}(?:acid|HCR)|soak\s+HCR|displac\w*.{0,35}acid).{0,100}'),
              ('趾端口开启或注入测试上下文',r'.{0,65}(?:toe\s+port\s+(?:opened|open|opoened)|open(?:ing|ed)?.{0,25}toe\s+port|injectivity\s+test).{0,100}')]
    for label,pattern in patterns:
        found=list(re.finditer(pattern,window,re.I))
        if found:cues.append((label,found[-1][0]))
    if cues:return '；'.join(c[0] for c in cues),' | '.join(c[1] for c in cues)
    if re.search(r'Interval\s+(?:Top|Base)\s+M[DO]|Stage\s+Formation',body,re.I):
        return '完井示意图或多栏表，需按图面关联',None
    return '压裂施工或其他工况尚未区分',None
