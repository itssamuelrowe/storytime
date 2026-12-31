<p align="center">
  <img src="web/img/logo.svg" alt="Storytime logo" width="96" height="96">
</p>

# Storytime

A text-to-speech audiobook generator that converts EPUB and Markdown files into high-quality MP3 audiobooks with natural-sounding narration.

**Website:** https://itssamuelrowe.github.io/storytime/ (landing page and a dashboard preview)

## Why I built this

I've dealt with severe eye strain for years, caused by bad reading angles and too much screen time. So I built Storytime to turn books into audiobooks I can listen to with my eyes closed. I use it myself, and I've finished a couple of books with it so far.

## Built on Kokoro

Storytime is built on [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M), an open-weight text-to-speech model with 82 million parameters. I love this model. It is small enough to run on a modest GPU (or a CPU), and it sounds far more natural than its size suggests.

Storytime adds the parts around the model that make long-form listening pleasant:

- Text extraction and cleanup for EPUB and Markdown
- Sentence-level synthesis with natural pauses at punctuation, paragraphs and headings
- Blending of several Kokoro voices into one, with small per-sentence variation
- Loudness normalization and light mastering for comfortable, consistent playback

## Audio sample

Listen to [`samples/voice_test.mp3`](samples/voice_test.mp3), generated from [`samples/voice_test.md`](samples/voice_test.md) with the default female voice. GitHub does not play audio inline, so download the file or use the "Raw" link.

To generate the same sample yourself:

```bash
python main.py samples/voice_test.md --output-dir sample_out
```

## Web UI
A browser UI sits on top of the same pipeline: a landing page and a dashboard. It needs no extra Python packages.
### Set up locally
The dashboard only works when `server.py` is running on your computer. The hosted site at https://itssamuelrowe.github.io/storytime/ has no backend. Its dashboard is a preview.
1. Get the code:
   ```bash
   git clone https://github.com/itssamuelrowe/storytime.git
   cd storytime
   ```
2. Install it. Kokoro needs Python 3.10 to 3.12:
   ```bash
   python3.12 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   ```
3. Start the server and choose where audiobooks are saved:
   ```bash
   python server.py --output-dir ~/audiobooks
   ```
   Without `--output-dir` it asks for the directory. The voice model downloads on first use.
4. Open http://127.0.0.1:8000/dashboard.
### Start the server
```bash
python server.py                       # asks for the output directory
python server.py --output-dir ~/books  # or pass it directly
```
| Option | Description |
|--------|-------------|
| `--output-dir` | Root directory for all generated audiobooks. If omitted, the server asks for it at startup (default: `output_audio`) |
| `--host` | Address to bind (default: `127.0.0.1`) |
| `--port` | Port to listen on (default: `8000`) |

Open http://127.0.0.1:8000 for the landing page and http://127.0.0.1:8000/dashboard for the dashboard.
### Dashboard
1. **Upload** an `.epub` or `.md` file (up to 200 MB).
2. **Choose chapters** with checkboxes or an index range, and click a chapter title to read its cleaned text.
3. **Set the output** by naming a folder inside the output directory chosen at startup. Existing folders are reused.
4. **Pick the model and voice**: the model, the female or male default blend or a custom blend, and the filler level. You can also skip chapters that already have an MP3 in the folder.
5. **Generate**, then pause, resume or cancel. Progress shows per chapter, with elapsed time, a time estimate, a full-width activity log, and RAM, VRAM and disk use (VRAM needs `nvidia-smi`). Hover the "i" icons for short explanations.
6. **Listen** to finished chapters in the Library, or download them.

Notes:
- Pause takes effect after the current sentence. Finished chapters are kept when you cancel.
- Uploaded books are held in memory, so restarting the server means uploading again. Generated MP3s stay on disk.
- One job runs at a time. The server only accepts requests addressed to `localhost`, `127.0.0.1` or `::1` when bound to the default host.
- Fonts load from Google Fonts. Offline, the pages fall back to system fonts.
### Project layout
```
main.py            Command-line tool and the audio pipeline classes
server.py          Web server and JSON API (standard library only)
web/
├── index.html     Landing page
├── dashboard.html Dashboard
├── css/styles.css Styles (design tokens follow the ElevenLabs DESIGN.md)
├── js/            common.js (nav, API helper, tooltips), landing.js (motion), dashboard.js
└── img/           logo.svg, favicon.svg
.github/workflows/pages.yml   Publishes web/ to GitHub Pages
```
### Hosted preview and demo mode
GitHub Pages serves static files only, so there is no `server.py` behind https://itssamuelrowe.github.io/storytime/. When the dashboard cannot reach the API, it switches to **demo mode** by itself:
- A banner explains that the page is a preview and lists the four setup steps with copy buttons.
- You can load a small built-in sample book to try the chapter list, text preview and settings.
- Uploading a file, or pressing Generate, shows a notice that points to the setup steps. Nothing is sent anywhere.

Demo mode starts only when no backend answers on a non-local address. On `localhost` or `127.0.0.1` a missing server shows an error instead. To see demo mode locally, open `http://127.0.0.1:8000/dashboard?demo=1`.
### Deploy the landing page to GitHub Pages
The workflow in `.github/workflows/pages.yml` copies `web/` and `samples/voice_test.mp3` into a static site and publishes it. It runs on every push to `main` that changes those files, and from the Actions tab ("Run workflow").

One-time setup in your fork or repository:
1. Open **Settings → Pages**.
2. Set **Source** to **GitHub Actions**. With the GitHub CLI: `gh api -X POST repos/<owner>/<repo>/pages -f build_type=workflow`.
3. Push to `main`. The site appears at `https://<owner>.github.io/<repo>/` after the workflow finishes.

All links in `web/` are relative, so the site works under the `/<repo>/` path that Pages uses, and also when served by `server.py`. To preview the Pages build on your machine:
```bash
mkdir -p /tmp/site/storytime/samples
cp -r web/. /tmp/site/storytime/ && cp samples/voice_test.mp3 /tmp/site/storytime/samples/
cd /tmp/site && python3 -m http.server 8200 --bind 0.0.0.0
```
Then open http://0.0.0.0:8200/storytime/. Using `127.0.0.1` there would show the "server not running" error instead of demo mode.
## Features

- Converts EPUB and Markdown files to MP3 audiobooks
- Generates separate MP3 files for each chapter/section
- Hybrid voice blending for natural-sounding narration (default female: af_heart/af_bella/af_sarah; male: am_michael/am_fenrir/am_puck)
- Professional audio post-processing (EQ, compression, -19 LUFS loudness normalization, 192 kbps MP3)
- Human-like delivery: sentence-level pacing, optional fillers, per-sentence voice variation
- Interactive chapter selection (EPUB)
- Index-based chapter range selection (EPUB)
- Extract-only mode for text extraction without audio generation

## Installation

Kokoro requires Python 3.10 to 3.12. Python 3.13 and newer are not supported yet.

```bash
python3.12 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```
`pip` installs the default PyTorch build for your platform. For an NVIDIA GPU, install the matching CUDA build first by following [pytorch.org](https://pytorch.org/get-started/locally/). The Kokoro model weights download on the first run. Storytime runs on CPU without a GPU, but more slowly.

## Usage

### Basic Command

```bash
python main.py <file>
```

Supported formats: `.epub`, `.md`

### Command-Line Options

| Option | Type | Description |
|--------|------|-------------|
| `filename` | Required | Path to the EPUB or Markdown file to process |
| `--output-dir` | Optional | Output directory for generated files (default: `output_audio`) |
| `--voice-type` | Optional | Voice gender: `male` or `female` (default: `female`) |
| `--start-chapter` | Optional | Starting chapter index, 0-based (EPUB only) |
| `--end-chapter` | Optional | Ending chapter index, 0-based, inclusive (EPUB only) |
| `--voices` | Optional | Custom voice blend, e.g. `af_heart:0.6,af_bella:0.4`. Weights are normalized; give a weight for every voice (a missing weight counts as 1.0). Overrides the default blend |
| `--disfluency` | Optional | Spoken fillers (um, uh, hmm): `off`, `light`, `medium`, `heavy` (default: `off`). `off` reads the text as written |
| `--keep-artifacts` | Flag | Retain intermediate files (raw markdown, processed text, raw audio) |
| `--extract-only` | Flag | Extract text artifacts only, no audio generation |
| `--print-toc` | Flag | Print table of contents with indexes and exit (EPUB only) |

### Examples

#### Print Table of Contents

Display all chapters with their indexes:

```bash
python main.py book.epub --print-toc
```

#### Generate All Chapters

Process the entire book with interactive chapter selection:

```bash
python main.py book.epub
```

#### Generate from Markdown

Process a Markdown file (splits on `#` and `##` headings):

```bash
python main.py document.md
```

#### Extract Text Only

Extract text artifacts without generating audio:

```bash
python main.py book.epub --extract-only
python main.py document.md --extract-only
```

#### Generate Specific Chapter Range

Generate chapters 0 through 5 using index-based selection:

```bash
python main.py book.epub --start-chapter 0 --end-chapter 5
```

#### Generate Single Chapter

Generate only chapter 3:

```bash
python main.py book.epub --start-chapter 3 --end-chapter 3
```

#### Custom Output Directory

Specify a custom output directory:

```bash
python main.py book.epub --output-dir my_audiobook
```

#### Male Voice

Use male voice narration:

```bash
python main.py book.epub --voice-type male
```

#### Custom Voice Blend

Blend your own voices with optional weights (weights are normalized):

```bash
python main.py book.epub --voices "af_heart:0.6,af_bella:0.4"
python main.py book.epub --voice-type male --voices "am_michael:0.5,am_fenrir:0.3,am_puck:0.2"
```

#### Compare Voice Blends

Render the sample text with several blends and listen to them back to back:

```bash
for blend in "af_heart" "af_heart:0.6,af_bella:0.4" "af_heart:0.5,af_nicole:0.5"; do
  python main.py samples/voice_test.md --voices "$blend" \
    --output-dir "blend_$(echo "$blend" | tr ':,' '__')"
done
```

#### Add Spoken Fillers

Fillers ("um", "uh", "hmm") are off by default. Turn them on for a more conversational feel:

```bash
python main.py book.epub --disfluency light
```

#### Keep Intermediate Files

Retain processing artifacts for debugging:

```bash
python main.py book.epub --keep-artifacts
```

## Output

The tool generates:

- **MP3 files**: One MP3 file per chapter/section, named after the chapter title
- **Temp directory**: Contains intermediate processing files (if `--keep-artifacts` or `--extract-only` is used)

### Output Structure

```
output_audio/
├── Chapter_1_Title.mp3
├── Chapter_2_Title.mp3
├── Chapter_3_Title.mp3
└── temp/
    ├── raw.md
    ├── processed.txt
    └── chunks.txt
```

## Supported Formats

### EPUB

- Full table of contents support
- Interactive and index-based chapter selection
- HTML-to-plaintext conversion with deduplication

### Markdown

- Splits into sections at `#` and `##` headings
- Heading text is used as the section title
- All sections are processed (no chapter range selection)

## Chapter Selection

Chapters are indexed starting from 0. Use `--print-toc` to view available chapters and their indexes before processing.

### Index-Based Selection (EPUB only)

- `--start-chapter 0 --end-chapter 2`: Generates chapters 0, 1, and 2
- `--start-chapter 5`: Generates from chapter 5 to the end
- `--end-chapter 10`: Generates from chapter 0 to chapter 10

### Error Handling

The tool validates chapter indexes and reports errors for:

- Invalid start chapter index (out of range)
- Invalid end chapter index (out of range or less than start)

## Limitations
- Narration is English only (American English voices).
- The output is synthetic speech and can mispronounce names, acronyms and unusual words.
- Only convert books you have the right to use. DRM-protected EPUBs are not supported.

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for details. Kokoro-82M is Apache 2.0 licensed as well.
