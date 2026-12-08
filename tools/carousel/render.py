import sys, json, os, subprocess, zipfile
import numpy as np, cv2
from PIL import Image, ImageDraw, ImageFont, ImageFilter
FONT="/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"
PW,PH=1080,720; FS=60; LH=66; CAP_C=612
def frame(video,t,work):
    p=f"{work}/raw_{t:.2f}.png"
    if not os.path.exists(p):
        subprocess.run(["ffmpeg","-v","error","-y","-ss",str(t),"-i",video,"-frames:v","1",p],check=True)
    return cv2.imread(p)
def clean(img, y0=875, y1=1035):
    # paint out burned-in white captions in the lower third
    band=img[y0:y1]; hsv=cv2.cvtColor(band,cv2.COLOR_BGR2HSV)
    m=((hsv[...,2]>175)&(hsv[...,1]<70)).astype(np.uint8)*255
    m=cv2.dilate(m,np.ones((7,7),np.uint8),iterations=2)
    full=np.zeros(img.shape[:2],np.uint8); full[y0:y1]=m
    return cv2.inpaint(img,full,6,cv2.INPAINT_TELEA), int(m.sum()/255)
def panel(img,y,text,alpha):
    h,w=img.shape[:2]; cw=w; ch=int(round(cw*2/3))
    crop=img[y:y+ch,0:cw]; crop=cv2.resize(crop,(PW,PH),interpolation=cv2.INTER_LANCZOS4)
    im=Image.fromarray(cv2.cvtColor(crop,cv2.COLOR_BGR2RGB)).convert("RGBA")
    shade=Image.new("RGBA",(PW,PH),(0,0,0,0)); d=ImageDraw.Draw(shade)
    for yy in range(430,PH):
        a=int(alpha*min(1,(yy-430)/120)); d.line([(0,yy),(PW,yy)],fill=(0,0,0,a))
    im=Image.alpha_composite(im,shade)
    f=ImageFont.truetype(FONT,FS); lines=text.split("\n")
    top=CAP_C-(len(lines)*LH)//2
    sh=Image.new("RGBA",(PW,PH),(0,0,0,0)); sd=ImageDraw.Draw(sh); td=ImageDraw.Draw(im)
    widths=[]
    for i,l in enumerate(lines):
        lw=f.getlength(l); widths.append(lw); x=(PW-lw)/2; yy=top+i*LH
        sd.text((x+2,yy+3),l,font=f,fill=(0,0,0,170))
    sh=sh.filter(ImageFilter.GaussianBlur(4)); im=Image.alpha_composite(im,sh); td=ImageDraw.Draw(im)
    for i,l in enumerate(lines):
        x=(PW-widths[i])/2; td.text((x,top+i*LH),l,font=f,fill=(255,255,255,255))
    return im.convert("RGB"), widths, (top, top+len(lines)*LH)
def main(manifest,out,work,video):
    if os.path.exists(out): sys.exit(f"refusing to overwrite {out}")
    os.makedirs(out); os.makedirs(work,exist_ok=True)
    m=json.load(open(manifest)); qa=[]; slides=[]
    for i,s in enumerate(m["slides"],1):
        canvas=Image.new("RGB",(PW,PH*2))
        for j,p in enumerate(("top","bottom")):
            img,npx=clean(frame(video,s[p]["time"],work))
            y=s[p].get("crop_y",m["crop_y"])
            pim,ws,band=panel(img,y,s[p]["text"],m["shade_alpha"])
            canvas.paste(pim,(0,j*PH))
            qa.append({"slide":i,"panel":p,"time":s[p]["time"],"max_line_px":round(max(ws)),"caption_band":band,"burned_px_removed":npx,
                       "warn":[w for w in (["line over 996px"] if max(ws)>996 else [])]})
        fn=f"{out}/slide_{i:02d}.jpg"; canvas.save(fn,quality=95); slides.append(fn)
    th=[Image.open(f).resize((270,360)) for f in slides]; cols=5; rows=(len(th)+cols-1)//cols
    pv=Image.new("RGB",(cols*270+(cols+1)*10,rows*360+(rows+1)*10),(20,20,20))
    for k,t in enumerate(th): pv.paste(t,(10+(k%cols)*280,10+(k//cols)*370))
    pv.save(f"{out}/preview.jpg",quality=90)
    json.dump(qa,open(f"{out}/qa.json","w"),indent=1)
    with zipfile.ZipFile(f"{out}/carousel.zip","w") as z:
        for f in slides: z.write(f,os.path.basename(f))
    print("ok",len(slides),"slides ->",out)
if __name__=="__main__": main(*sys.argv[1:])
