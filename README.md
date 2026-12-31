# startup
Marketing Gaming

## ytauto: YouTube automation in Python

One command goes from an idea to an uploaded video:

| Step | What happens | Uses |
|---|---|---|
| 1. Script | Picks a topic (or takes yours), researches it on the web, writes the script, title, description and tags | Claude API |
| 2. Voice | Narrates each scene, with word timings for captions | Edge TTS, or Piper locally |
| 3. Visuals | Finds matching stock clips, makes the thumbnail | Pexels, Pillow |
| 4. Render | Joins clips, voice, captions and optional music at YouTube loudness | ffmpeg |
| 5. Upload | Uploads video, thumbnail and subtitles, now or on a schedule | YouTube Data API |

### Setup

You need Python 3.11+ and ffmpeg (a build with libass).

```bash
python -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r requirements.txt
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
export PEXELS_API_KEY=...        # free from pexels.com/api; without it you get plain title cards
```

**YouTube access (once):**

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable **YouTube Data API v3**.
2. Set up the OAuth consent screen and add your channel's Google account as a test user.
3. Create an OAuth client ID of type **Desktop app**, and save its file here as `client_secret.json`.
4. Run `python -m ytauto auth` on a computer with a browser. This creates `token.json`.

Keep `client_secret.json` and `token.json` secret; git already ignores them.

### Use

Set your niche, voice and style in `config.toml`, then:

```bash
python -m ytauto run                                  # Claude picks the topic; uploads as private
python -m ytauto run --topic "Why game demos work"
python -m ytauto run --format short                   # vertical Short
python -m ytauto run --no-upload                      # just make the video
python -m ytauto upload runs/<folder>                 # upload it later
python -m ytauto run --publish-at 2027-01-15T18:00+05:30
python -m ytauto run --script examples/script.json    # your own script, no Claude
python -m ytauto run --resume runs/<folder>           # continue after a failure
```

Each video gets a folder in `runs/` with `script.json`, `final.mp4`, `thumbnail.jpg` and
`captions.srt`. Its `work/` subfolder can be deleted afterwards.

For one video a day, add this to `crontab -e`:

```
37 9 * * * cd /path/to/startup && .venv/bin/python -m ytauto run >> ytauto.log 2>&1
```

### Good to know

- **Uploads are private by default.** Watch each video before making it public: check the facts,
  since the script is written by AI. Change `[upload] privacy` once you trust the output.
- **YouTube does not monetise mass-produced, repetitive videos.** Add your own angle and vary them.
- **Google sign-in can expire after 7 days** while the OAuth app is in "Testing". Publish the app
  in the consent screen settings for unattended use.
- **Edge TTS is an unofficial client** of Microsoft's service and could stop working. For a local
  voice, `pip install piper-tts`, then set `provider = "piper"` and a Piper voice name. Check the
  licence of the voice you choose.
- **Other languages:** change `language`, the voice and `caption_language`, and set `font_file` to a
  font covering that script.
- **Claude Opus 5.6 needs 30-day data retention.** Under zero data retention, use `claude-opus-5-5`.
- An upload cut off at an unknown point is not repeated automatically, to avoid duplicates.

### Tests

```bash
pip install -r requirements-dev.txt && pytest
```
