import subprocess, glob, os, re
from funasr import AutoModel

ROOT="D:/ai/out/job-whisper"
F="./ffmpeg/bin/ffmpeg.exe"
m=AutoModel(model="paraformer-zh",vad_model="fsmn-vad",punc_model="ct-punc",disable_update=True)

def asr_file(path):
    r=m.generate(input=path,batch_size_s=300,sentence_timestamp=True)
    return "。".join(s.get("text","") for s in r[0].get("sentence_info",[]))

def ass_text(path):
    txt=open(path,encoding="utf-8").read(); out=[]
    for ln in txt.splitlines():
        if ln.startswith("Dialogue:"):
            parts=ln.split(","); t=",".join(parts[9:])
            t=re.sub(r"\{.*?\}","",t).replace("\\N"," ")
            out.append(t)
    return "。".join(out)

def bigrams(s):
    s=re.sub(r"[^\u4e00-\u9fff]","",s)
    return set(s[i:i+2] for i in range(len(s)-1))

mp4s=sorted(glob.glob(ROOT+"/*.mp4"))
for mp4 in mp4s:
    base=os.path.splitext(os.path.basename(mp4))[0]
    idx=re.match(r"(\d+)",base).group(1)
    assp=ROOT+"/subtitles/"+idx+".ass"
    wav="_v_"+base+".wav"
    subprocess.run([F,"-y","-i",mp4,"-vn","-ac","1","-ar","16000","-f","wav",wav],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    asr=asr_file(wav); sub=ass_text(assp)
    ba=bigrams(asr); bs=bigrams(sub)
    inter=len(ba&bs); union=len(ba|bs)
    # 字幕能被重识别覆盖的比例
    covered=len(bs&ba)/max(1,len(bs))
    print(f"{base}: 字幕重叠率={covered*100:.0f}%  并集Jaccard={inter/max(1,union)*100:.0f}%")
