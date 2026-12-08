# Reel → transcript → split-screen carousel

These run in the `HSF-Content-OS` cloud environment. It allows Instagram's video CDN and the Hugging Face model hosts.

```bash
pip install --break-system-packages -q faster-whisper opencv-python-headless
HF_HUB_DISABLE_XET=1 python3 transcribe.py video.mp4 transcript.json   # small.en, word timestamps
python3 ctools.py words   transcript.json 28 99        # words with times
python3 ctools.py pauses  transcript.json 28 99        # speech gaps (not needed for frame picks, see below)
python3 ctools.py measure video.mp4 grid.jpg 31.2,45.5 # 100px grid to read crop Y / chin
python3 render.py manifest.json out_dir work_dir video.mp4   # refuses to overwrite out_dir
```

- Get the video: the Meta Ads connector's `ads_get_ig_media` returns a `media_url` for your own reels. Download it with curl.
- `render.py` paints out white burned-in captions in source y 875–1035 (720×1280 export). It crops full width at 3:2 from `crop_y` and puts 60px Liberation Sans Bold captions at panel y ~545–679.
- The manifest format is the same as in `content/*/carousel/manifest.json`.

## Frame picks (Travis, Dec 8 2026)

- **Don't force closed-mouth frames. It looks weird.** Take a natural talking frame from the moment the line is said.
- Still skip blinks, motion blur, and hands crossing the caption zone.
