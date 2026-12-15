"""Generate aggregate results and a Korean CPU chart from replay results."""
import json,struct
from pathlib import Path
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.font_manager import fontManager,FontProperties
root=Path(__file__).resolve().parent
results=root/'results'
labels={'canref':'CAN · 순정 내비','battery':'배터리 · 온도','radar':'전방 레이더 해석','tracking':'차량 추적','hud':'HUD 좌표 변환','notice':'두 가지 알림'}
def load(m,key):return json.loads((results/(m+'.'+key+'.json')).read_text())
def span(i):
    with (root/'data'/f'{i:03d}.notice').open('rb') as stream:
        start=struct.unpack('<Q',stream.read(8))[0]
        stream.seek(-136,2)
        end=struct.unpack('<Q',stream.read(8))[0]
        return (end-start)/1e9
rows=[]
for m,name in labels.items():
    check=load(m,'check')
    assert len(check)==120 and all(x['equal'] for x in check)
    meta={'mode':m,'label':name,'nonempty':sum(x['rows']>0 for x in check),'rows':sum(x['rows'] for x in check),
          'bench_rows':sum(x['rows'] for x in check[:12])}
    for key in ['lead','warning','completed','mature']:
        if key in check[0]:meta[key]=sum(x[key] for x in check)
    for k in ['bench','lean']:
        r=load(m,k)
        assert r['segments']==12
        meta[k]=[r['python_ms'],r['rust_ms'],r['percent_less']]
    rows.append(meta)
summary={'check_seconds':sum(map(span,range(120))),'bench_seconds':sum(map(span,range(12))),'items':rows}
for k in ['bench','lean']:
    py=sum(x[k][0] for x in rows)
    rs=sum(x[k][1] for x in rows)
    summary[k]=[py,rs,100*(1-rs/py)]
    print(k,summary[k])
for x in rows:print(x['mode'],x['rows'],x['lean'])
(results/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf8')
font=Path('C:/Windows/Fonts/malgun.ttf')
if font.exists():
    fontManager.addfont(str(font))
    plt.rcParams['font.family']=FontProperties(fname=font).get_name()
plt.rcParams['axes.unicode_minus']=False
fig,ax=plt.subplots(figsize=(10,4.55),dpi=150)
fig.subplots_adjust(left=.21,right=.73,bottom=.18,top=.76)
ax.set_xlim(0,100)
ax.set_ylim(-.6,len(rows)-.4)
ax.invert_yaxis()
ax.set_axis_off()
fig.text(.025,.90,'PV5  |  동일 로그 처리에 쓴 CPU 시간',fontsize=16,weight='bold',color='#112b43')
fig.text(.026,.817,'Windows PC  ·  주행 12건에서 한 구간씩  ·  Python 검증용 출력 제외  ·  3회 중앙값',fontsize=10,color='#465a71')
for i,x in enumerate(rows):
    p,r,less=x['lean']
    ax.barh(i,100,color='#e0e8f1',height=.48)
    ax.barh(i,100-less,color='#008771',height=.48)
    ax.text(-3,i,x['label'],ha='right',va='center',fontsize=10,color='#213752')
    ax.text(98,i,f'{less:.1f}% 감소',ha='right',va='center',fontsize=9,weight='bold',color='#006b5b')
    ax.text(125,i,f'{p:,.1f}',ha='right',va='center',fontsize=10,color='#213752')
    ax.text(145,i,f'{r:,.2f}',ha='right',va='center',fontsize=10,color='#006b5b')
for x,name in [(125,'Python (ms)'),(145,'Rust (ms)')]:
    ax.text(x,-.65,name,ha='right',va='center',fontsize=9,color='#52667b')
fig.text(.025,.075,'각 행에서 회색 전체 길이는 Python 시간, 녹색은 Rust 시간입니다. 콤마 기기 전체 CPU 사용률은 측정하지 않았습니다.',fontsize=9,color='#405468')
fig.savefig(root/'cpu.png',facecolor='white')
