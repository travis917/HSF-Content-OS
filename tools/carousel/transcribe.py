import sys, json, subprocess, numpy as np
from faster_whisper import WhisperModel
src, out = sys.argv[1], sys.argv[2]
raw = subprocess.run(["ffmpeg","-v","error","-i",src,"-ac","1","-ar","16000","-f","s16le","-"],capture_output=True,check=True).stdout
audio = np.frombuffer(raw, np.int16).astype(np.float32)/32768.0
m = WhisperModel("small.en", device="cpu", compute_type="int8")
segs, info = m.transcribe(audio, word_timestamps=True, vad_filter=False, beam_size=5)
res = []
for s in segs:
    res.append({"start": round(s.start,2), "end": round(s.end,2), "text": s.text.strip(),
                "words": [{"w": w.word, "s": round(w.start,2), "e": round(w.end,2)} for w in s.words]})
json.dump(res, open(out,"w"), indent=1)
for r in res: print(f"[{r['start']:6.2f}-{r['end']:6.2f}] {r['text']}")
