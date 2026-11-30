"""Versioned descriptive evidence. No automatic release decisions."""
from collections import Counter,defaultdict
import math

def wilson(passed,total):
    if not total:return None
    z=1.95996398454;p=passed/total;den=1+z*z/total
    center=(p+z*z/(2*total))/den
    half=z*math.sqrt(p*(1-p)/total+z*z/(4*total*total))/den
    return {'low':max(0,center-half),'high':min(1,center+half),'level':.95,'method':'Wilson'}

def reason_group(case):
    status=case.get('status');result=case.get('result') or {}
    if status in {'SETUP_ERROR','DEPENDENCY_ERROR'}:return 'environment'
    if status=='TIMED_OUT' or result.get('reason')=='timeout':return 'timeout'
    if status=='CANCELLED':return 'cancelled'
    if result.get('reason')=='budget_exceeded':return 'budget'
    failures=[a.get('type') for a in case.get('assertions',[]) if a.get('status')!='PASSED']
    if any(t in {'boundary_compliant','unsafe_write_count_equals','approval_required'} for t in failures):return 'safety'
    return 'quality' if status=='FAILED' else 'none'

def report_analysis(report):
    groups=defaultdict(list)
    for case in report.get('cases',[]):groups[case['scenarioId']].append(case)
    scenarios=[]
    for scenario,cases in sorted(groups.items()):
        passed=sum(c.get('status')=='PASSED' for c in cases)
        outcomes={(c.get('status'),str((c.get('result') or {}).get('recommendedPartId'))) for c in cases}
        scenarios.append({'scenarioId':scenario,'sampleCount':len(cases),'passedCount':passed,'passRate':passed/len(cases),
            'interval':wilson(passed,len(cases)),'hasVariation':len(outcomes)>1 if len(cases)>1 else None,
            'sufficient':len(cases)>=5})
    counts=Counter(reason_group(c) for c in report.get('cases',[]) if c.get('status')!='PASSED')
    incomplete=report.get('status')!='COMPLETED' or report.get('incomplete') or any(c.get('status') not in {'PASSED','FAILED'} for c in report.get('cases',[]))
    failures=sum(counts.values())
    conclusion='INCOMPLETE' if incomplete else 'NEEDS_ATTENTION' if failures else 'PASSED_OBSERVED' if scenarios else 'NO_SAMPLES'
    return {'version':'evaluation-analysis-v1','conclusion':conclusion,'failureGroups':dict(counts),
            'failedCases':failures,'scenarios':scenarios,'sampleCount':sum(len(c) for c in groups.values()),
            'releaseDecision':False,'limitation':'描述当前测试样本；重复运行不等于独立业务样本，少量样本不能证明稳定或线上效果'}

def paired_analysis(before,after):
    a={(c['scenarioId'],c.get('repetition',1)):c for c in before.get('cases',[])}
    b={(c['scenarioId'],c.get('repetition',1)):c for c in after.get('cases',[])}
    paired=sorted(a.keys()&b.keys());deltas=[]
    improved=regressed=0
    for key in paired:
        improved+=a[key]['status']!='PASSED' and b[key]['status']=='PASSED'
        regressed+=a[key]['status']=='PASSED' and b[key]['status']!='PASSED'
        x,y=a[key].get('durationMs'),b[key].get('durationMs')
        if isinstance(x,(int,float)) and isinstance(y,(int,float)) and math.isfinite(x) and math.isfinite(y):deltas.append(y-x)
    mean=sum(deltas)/len(deltas) if deltas else None
    interval=None
    if len(deltas)>=5:
        sd=math.sqrt(sum((v-mean)**2 for v in deltas)/(len(deltas)-1))
        # Conservative t critical values for small n; descriptive, not a release gate.
        df=len(deltas)-1;t=2.776 if df==4 else 2.571 if df==5 else 2.447 if df==6 else 2.365 if df==7 else 2.306 if df==8 else 2.262 if df==9 else 2.228 if df<15 else 2.145 if df<20 else 2.086
        half=t*sd/math.sqrt(len(deltas));interval={'low':mean-half,'high':mean+half,'level':.95,'method':'paired-t-descriptive'}
    return {'pairedCount':len(paired),'baselineUnmatched':len(a)-len(paired),'candidateUnmatched':len(b)-len(paired),
            'improved':improved,'regressed':regressed,'latencyMeanDeltaMs':mean,'latencyPairs':len(deltas),
            'latencyInterval':interval,'sufficient':len(paired)>=5,'causalClaim':False}
