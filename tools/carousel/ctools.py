import sys, json, subprocess
from PIL import Image, ImageDraw, ImageFont
FONT="/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
def grab(video, t, out):
    subprocess.run(["ffmpeg","-v","error","-y","-ss",str(t),"-i",video,"-frames:v","1",out],check=True)
def cmd_measure(video, out, times):
    ims=[]
    for t in times.split(","):
        p=f"/tmp/claude-0/s/937801718778/scratchpad/carousel/work/_m_{t}.png"; grab(video,t,p)
        im=Image.open(p).convert("RGB"); d=ImageDraw.Draw(im); f=ImageFont.truetype(FONT,18)
        for y in range(0,im.height,100):
            d.line([(0,y),(im.width,y)],fill=(255,0,0) if y%200==0 else (255,150,150),width=1); d.text((4,y+2),str(y),fill=(255,255,0),font=f)
        for x in range(0,im.width,100):
            d.line([(x,0),(x,im.height)],fill=(255,150,150),width=1)
        d.text((im.width-120,10),f"t={t}",fill=(0,255,0),font=ImageFont.truetype(FONT,28))
        ims.append(im)
    W=sum(i.width for i in ims); H=max(i.height for i in ims)
    sheet=Image.new("RGB",(W,H)); x=0
    for i in ims: sheet.paste(i,(x,0)); x+=i.width
    sheet.save(out,quality=85)
def cmd_pauses(tj, a, b):
    segs=json.load(open(tj)); words=[w for s in segs for w in s["words"]]
    a,b=float(a),float(b); prev=None
    for w in words:
        if w["s"]<a or w["s"]>b: prev=w; continue
        if prev and w["s"]-prev["e"]>0.15: print(f"gap  {prev['e']:.2f}-{w['s']:.2f}  mid {(prev['e']+w['s'])/2:.2f}  before '{w['w'].strip()}'")
        if w["w"].strip().lower()[:1] in "bmp": print(f"bmp  {w['s']:.2f}+0.03 '{w['w'].strip()}'")
        prev=w
def cmd_words(tj,a,b):
    segs=json.load(open(tj)); a,b=float(a),float(b)
    print(" ".join(f"{w['w'].strip()}@{w['s']:.1f}" for s in segs for w in s["words"] if a<=w["s"]<=b))
if __name__=="__main__":
    c=sys.argv[1]; {"measure":cmd_measure,"pauses":cmd_pauses,"words":cmd_words}[c](*sys.argv[2:])
