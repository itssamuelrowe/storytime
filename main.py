import os
import sys
import time
import argparse
import re
import random
import logging
import shutil
import traceback
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import torch
import psutil
import ebooklib
from ebooklib import epub
from bs4 import BeautifulSoup
from markdownify import markdownify as md
from markdown import markdown
from pathlib import Path
from tqdm import tqdm
from kokoro import KPipeline
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pedalboard import (
    Pedalboard, 
    Compressor, 
    Reverb, 
    Limiter, 
    Distortion, 
    HighShelfFilter, 
    LowShelfFilter,
    PeakFilter,
    HighpassFilter,
    LowpassFilter
)
from pedalboard.io import AudioFile
try:
    import pyloudnorm as pyln
except ImportError:
    pyln = None

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S'
)
log = logging.getLogger(__name__)

# Suppress noisy third-party warnings
logging.getLogger('kokoro').setLevel(logging.ERROR)
logging.getLogger('misaki').setLevel(logging.ERROR)


class SystemMonitor:
    """Reports system health: RAM, disk, and VRAM usage."""

    @staticmethod
    def get_status(output_dir=None):
        mem = psutil.virtual_memory()
        ram_used_gb = mem.used / (1024 ** 3)
        ram_total_gb = mem.total / (1024 ** 3)
        ram_pct = mem.percent

        disk_path = str(output_dir) if output_dir else '/'
        disk = shutil.disk_usage(disk_path)
        disk_free_gb = disk.free / (1024 ** 3)
        disk_total_gb = disk.total / (1024 ** 3)

        status = (
            f"RAM: {ram_used_gb:.1f}/{ram_total_gb:.1f} GB ({ram_pct}%) | "
            f"Disk free: {disk_free_gb:.1f}/{disk_total_gb:.1f} GB"
        )

        if torch.cuda.is_available():
            vram_used = torch.cuda.memory_allocated() / (1024 ** 3)
            vram_total = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
            vram_pct = (vram_used / vram_total) * 100 if vram_total > 0 else 0
            status += f" | VRAM: {vram_used:.1f}/{vram_total:.1f} GB ({vram_pct:.0f}%)"

        return status

    @staticmethod
    def log_status(output_dir=None):
        log.info(f"System: {SystemMonitor.get_status(output_dir)}")


class AudiobookConfig:
    """Configuration settings for the audiobook generation pipeline."""
    
    # Default voice blends: (voice name, weight). Chosen for quality using the Kokoro
    # voice grades (af_heart A, af_bella A-, af_nicole B-, am_michael/fenrir/puck C+).
    # The first voices dominate and are similar to each other (heart/bella and fenrir/puck
    # have ~0.8 cosine similarity), which keeps the blend coherent. The third voice adds a
    # little softness and variety. am_adam was dropped (graded F+).
    DEFAULT_VOICES = {
        'female': [('af_heart', 0.50), ('af_nicole', 0.50)],
        'male': [('am_michael', 0.50), ('am_fenrir', 0.30), ('am_puck', 0.20)],
    }
    @staticmethod
    def parse_voices(spec):
        """Parses 'af_heart:0.6,af_bella:0.4' (weights optional, default equal) into a list."""
        voices = []
        for part in spec.split(','):
            part = part.strip()
            if not part:
                continue
            name, _, weight = part.partition(':')
            voices.append((name.strip(), float(weight) if weight else 1.0))
        if not voices:
            raise ValueError(f"No voices found in '{spec}'")
        return voices
    def __init__(self, output_directory, voice_type='female', voices=None):
        self.voice_type = voice_type
        self.voices = self.parse_voices(voices) if voices else list(self.DEFAULT_VOICES[voice_type])
        total = sum(weight for _, weight in self.voices)
        self.voices = [(name, weight / total) for name, weight in self.voices]
        # The first voice is the fallback if blending fails.
        self.voice_1 = self.voices[0][0]
        self.output_dir = Path(output_directory)
        self.temp_dir = self.output_dir / 'temp'
        self.sample_rate = 24000
        
        # Ensure directories exist.
        self.output_dir.mkdir(exist_ok=True)
        self.temp_dir.mkdir(exist_ok=True)


# Sentence-final punctuation and characters that may close a quotation or bracket.
TERMINAL_CHARS = '.!?…'
CLOSING_CHARS = '"”’\')]'
# Reference RMS level (dBFS) that every synthesized utterance is normalized to.
# Breaths and fillers are placed relative to this level.
SPEECH_RMS_DB = -23.0
def _rms_db(samples):
    """Returns the RMS level of a mono float array in dBFS."""
    if samples.size == 0:
        return -120.0
    return 20.0 * np.log10(np.sqrt(np.mean(np.square(samples, dtype=np.float64))) + 1e-9)
def _db_to_gain(db):
    """Converts decibels to a linear gain factor."""
    return 10.0 ** (db / 20.0)
def _normalize_rms(samples, target_db, max_gain_db=24.0):
    """Scales samples to a target RMS level without letting peaks exceed 0.95."""
    if samples.size == 0:
        return samples
    gain_db = min(target_db - _rms_db(samples), max_gain_db)
    gain = _db_to_gain(gain_db)
    peak = float(np.max(np.abs(samples)))
    if peak * gain > 0.95:
        gain = 0.95 / peak
    return (samples * gain).astype(np.float32)
def _trim_silence(samples, sample_rate, threshold_db=-50.0, keep_ms=12):
    """Removes leading and trailing silence, keeping a few milliseconds of margin."""
    frame = max(1, int(sample_rate * 0.005))
    frame_count = samples.size // frame
    if frame_count == 0:
        return samples
    frames = samples[:frame_count * frame].reshape(frame_count, frame).astype(np.float64)
    levels = 20.0 * np.log10(np.sqrt(np.mean(frames ** 2, axis=1)) + 1e-9)
    active = np.where(levels > threshold_db)[0]
    if active.size == 0:
        return samples[:0]
    keep = int(sample_rate * keep_ms / 1000)
    start = max(0, active[0] * frame - keep)
    end = min(samples.size, (active[-1] + 1) * frame + keep)
    return samples[start:end]
def _fade(samples, sample_rate, fade_in_ms, fade_out_ms):
    """Applies raised-cosine fades to avoid clicks at segment edges."""
    samples = samples.copy()
    fade_in = min(int(sample_rate * fade_in_ms / 1000), samples.size // 2)
    fade_out = min(int(sample_rate * fade_out_ms / 1000), samples.size // 2)
    if fade_in > 1:
        samples[:fade_in] *= (0.5 - 0.5 * np.cos(np.linspace(0, np.pi, fade_in))).astype(np.float32)
    if fade_out > 1:
        samples[-fade_out:] *= (0.5 + 0.5 * np.cos(np.linspace(0, np.pi, fade_out))).astype(np.float32)
    return samples
def _resample_speed(samples, factor):
    """Changes playback speed (and therefore pitch) by a factor using linear interpolation."""
    if samples.size < 2 or abs(factor - 1.0) < 1e-3:
        return samples
    new_length = max(2, int(samples.size / factor))
    positions = np.linspace(0, samples.size - 1, new_length)
    return np.interp(positions, np.arange(samples.size), samples).astype(np.float32)
def _silence(sample_rate, milliseconds):
    """Returns digital silence of the requested length."""
    return np.zeros(max(0, int(sample_rate * milliseconds / 1000)), dtype=np.float32)
class VoiceBlender:
    """Handles voice blending operations for creating hybrid voice profiles."""
    def __init__(self, pipeline, device):
        self.pipeline = pipeline
        self.device = device
        # Keep a handle on the original loader so later monkeypatching of the pipeline
        # (done during generation) cannot affect blending.
        self._raw_load_voice = pipeline.load_voice
        self._voice_cache = {}
    def _load_voice(self, name):
        """Loads a voice tensor once and reuses it."""
        if name not in self._voice_cache:
            self._voice_cache[name] = self._raw_load_voice(name)
        return self._voice_cache[name]
    def blend(self, weighted_voices):
        """Weighted average of voice tensors, given [(name, weight), ...]. Raises on failure."""
        total = sum(weight for _, weight in weighted_voices)
        blended = None
        for name, weight in weighted_voices:
            voice = self._load_voice(name)
            if isinstance(voice, torch.Tensor):
                voice = voice.to(self.device)
            part = voice * (weight / total)
            blended = part if blended is None else blended + part
        return blended
    def blend_voices(self, weighted_voices):
        """
        Blends several voices into one hybrid voice profile. Blending the best-rated
        voices gives a distinct character instead of any single voice's quirks.
        """
        description = ' + '.join(f"{name} ({weight*100:.0f}%)" for name, weight in weighted_voices)
        log.info(f"Blending voices: {description}")
        try:
            return self.blend(weighted_voices)
        except Exception as e:
            log.warning(f"Could not blend voices ({e}). Using {weighted_voices[0][0]} only.")
            return weighted_voices[0][0]
    def get_dynamic_voices(self, weighted_voices, spread=0.15, primary_scale=1.0):
        """
        Returns the weights with small random variation (+-15% relative). Human voices
        shift timbre slightly with fatigue, emotion and posture, so a per-sentence
        variation avoids the static sound of one fixed voice. primary_scale < 1 moves
        the blend toward the secondary voices (used for quoted speech).
        """
        varied = []
        for index, (name, weight) in enumerate(weighted_voices):
            weight *= 1.0 + random.uniform(-spread, spread)
            if index == 0:
                weight *= primary_scale
            varied.append((name, weight))
        return varied
class TextProcessor:
    """Handles text extraction, normalization, and cleaning operations."""
    
    def __init__(self):
        pass
    
    def _markdown_to_plaintext(self, text):
        """Converts markdown to plaintext."""
        # Remove markdown images and links before conversion
        text = re.sub(r'!\[([^\]]*)\]\([^\)]+\)', '', text)  # Remove images
        text = re.sub(r'\[([^\]]*)\]\([^\)]+\)', r'\1', text)  # Convert links to text
        
        html = markdown(text, extensions=['extra'])
        soup = BeautifulSoup(html, 'html.parser')

        return soup.get_text()
    
    def _html_to_plaintext(self, html_content):
        """Converts HTML directly to plaintext with clean formatting."""
        soup = BeautifulSoup(html_content, 'html.parser')
        # Remove non-text elements
        for tag in soup.find_all(['img', 'figcaption', 'figure', 'style', 'script']):
            tag.decompose()
        
        # Find leaf block elements (blocks that don't contain other blocks)
        block_tags = ['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'blockquote']
        blocks = soup.find_all(block_tags)
        
        if blocks:
            paragraphs = []
            seen = set()
            for block in blocks:
                text = re.sub(r'\s+', ' ', block.get_text(separator=' ')).strip()
                if text and text not in seen:
                    seen.add(text)
                    paragraphs.append(text)
            return '\n\n'.join(paragraphs)
        
        # Fallback: collapse whitespace in raw text
        text = soup.get_text()
        lines = [re.sub(r'\s+', ' ', line).strip() for line in text.split('\n')]
        lines = [l for l in lines if l]
        return '\n\n'.join(lines)
    
    def _url_to_words(self, match):
        """Converts a URL into spoken words."""
        url = match.group(0)
        replacements = [
            ('://', ' colon forward slash forward slash '),
            ('/', ' forward slash '),
            ('.', ' dot '),
            ('-', ' dash '),
            ('_', ' underscore '),
            ('?', ' question mark '),
            ('&', ' ampersand '),
            ('=', ' equals '),
            ('#', ' hash '),
            ('@', ' at '),
            (':', ' colon '),
        ]
        for old, new in replacements:
            url = url.replace(old, new)
        return url.strip()

    def normalize_text(self, text):
        """Applies basic text normalization to remove formatting artifacts."""
        text = re.sub(r'https?://[^\s)>]+', self._url_to_words, text)
        return text.strip()
    

    def _display_toc_and_select(self, book):
        """Displays EPUB table of contents and prompts user to select chapters."""
        toc = book.toc
        chapters = []
        
        print("\n=== Table of Contents ===")
        for index, item in enumerate(toc, 1):
            if isinstance(item, tuple):
                section = item[0]
                title = section.title
                href = section.href.split('#')[0]
            else:
                title = item.title
                href = item.href.split('#')[0]
            chapters.append((title, href))
            print(f"{index}. {title}")
        
        print("\nEnter chapter range (e.g., '1' for chapter 1, '1-5' for chapters 1-5, or 'all'):")
        user_input = input("> ").strip().lower()
        
        if user_input == 'all':
            return [href for _, href in chapters]
        elif '-' in user_input:
            start, end = user_input.split('-')
            start_index = int(start) - 1
            end_index = int(end)
            return [href for _, href in chapters[start_index:end_index]]
        else:
            index = int(user_input) - 1
            return [chapters[index][1]]
    
    def _process_chapter(self, chapter_content, batch_num=0, is_html=False):
        """Processes a whole chapter through normalization and chunking."""
        # Convert to plaintext
        if is_html:
            plaintext = self._html_to_plaintext(chapter_content)
        else:
            # Remove XML declaration
            chapter_content = re.sub(r"xml version=['\"].*?['\"]\s*encoding=['\"].*?['\"]\?", '', chapter_content)
            # Remove code blocks and inline code
            chapter_content = re.sub(r'```[\s\S]*?```', '', chapter_content)
            chapter_content = re.sub(r'`[^`]+`', '', chapter_content)
            plaintext = self._markdown_to_plaintext(chapter_content)
        
        # Normalize the plaintext
        normalized = self.normalize_text(plaintext)
        
        # Split into smaller chunks for TTS processing.
        # Prioritize paragraph breaks, then full sentences (ending with punctuation followed by space).
        # Avoid splitting mid-sentence by using sentence-terminal patterns.
        tts_splitter = RecursiveCharacterTextSplitter(
            chunk_size=650, chunk_overlap=0, separators=["\n\n", ".\n", "!\n", "?\n", ". ", "! ", "? ", "; ", ", "],
            keep_separator="end", strip_whitespace=False
        )
        chunks = tts_splitter.split_text(normalized)
        # Re-attach trailing separators that belong to the previous chunk
        # A chunk that ends at a paragraph break keeps a trailing blank line so the audio
        # generator can pause and breathe at paragraph boundaries.
        cleaned_chunks = []
        for chunk in chunks:
            body = chunk.strip()
            if not body:
                continue
            ends_paragraph = chunk.rstrip(' \t').endswith('\n\n')
            cleaned_chunks.append(body + '\n\n' if ends_paragraph else body)
        chunks = cleaned_chunks

        return normalized, chunks
    
    def extract_and_chunk_markdown(self, filename):
        """Extracts text from a Markdown file and processes it."""
        log.info(f"Extracting Markdown: {filename}")

        with open(filename, 'r', encoding='utf-8') as f:
            markdown_text = f.read()

        # Split by headings to create chapters
        chapters = re.split(r'(?=^#{1,2}\s)', markdown_text, flags=re.MULTILINE)
        chapters = [c for c in chapters if c.strip()]

        chapter_titles = []
        chapter_chunks = []
        processed_sections = []

        for index, chapter in enumerate(tqdm(chapters, desc="Parsing", unit="sec", leave=False)):
            title_match = re.match(r'^#{1,2}\s+(.+)', chapter)
            title = title_match.group(1).strip() if title_match else f"Section_{index+1}"
            chapter_titles.append(title)
            processed, chunks = self._process_chapter(chapter, index, is_html=False)
            processed_sections.append(processed)
            chapter_chunks.append(chunks)

        processed_text = '\n\n'.join(processed_sections)
        return markdown_text, processed_text, chapter_chunks, chapter_titles

    def _flatten_toc(self, toc):
        """Flattens nested TOC into a list of (title, href) leaf entries."""
        entries = []
        for item in toc:
            if isinstance(item, tuple):
                section, children = item[0], item[1]
                entries.append((section.title.strip(), section.href.split('#')[0]))
                entries.extend(self._flatten_toc(children))
            else:
                entries.append((item.title.strip(), item.href.split('#')[0]))
        return entries

    def extract_and_chunk_epub(self, filename, start_chapter, end_chapter):
        """Extracts text from EPUB and processes directly from HTML."""
        log.info(f"Extracting EPUB: {filename}")
        
        book = epub.read_epub(filename)
        toc = book.toc
        
        # Flatten TOC to get every section as its own entry
        flat_toc = self._flatten_toc(toc)
        
        # Deduplicate by href (same xhtml file referenced multiple times)
        seen = set()
        chapter_list = []
        for title, href in flat_toc:
            if href not in seen:
                seen.add(href)
                chapter_list.append((title, href))
        
        # Handle chapter selection
        if start_chapter is not None or end_chapter is not None:
            start_index = int(start_chapter) if start_chapter else 0
            end_index = int(end_chapter) + 1 if end_chapter else len(chapter_list)
            
            if start_index < 0 or start_index >= len(chapter_list):
                log.error(f"Invalid start chapter index {start_index}. Valid range: 0-{len(chapter_list)-1}")
                sys.exit(1)
            if end_index <= start_index or end_index > len(chapter_list):
                log.error(f"Invalid end chapter index {end_chapter}. Valid range: {start_index}-{len(chapter_list)-1}")
                sys.exit(1)
            
            selected = chapter_list[start_index:end_index]
        else:
            selected_hrefs = self._display_toc_and_select(book)
            selected = [(t, h) for t, h in chapter_list if h in selected_hrefs]
        
        # Build href -> html map
        href_to_html = {}
        for item in book.get_items():
            if item.get_type() == ebooklib.ITEM_DOCUMENT:
                item_name = item.get_name()
                for _, href in selected:
                    if href in item_name and href not in href_to_html:
                        href_to_html[href] = item.get_content().decode('utf-8', errors='ignore')
                        break
        
        # Build chapters list
        chapters = []
        chapter_titles = []
        for title, href in selected:
            if href in href_to_html:
                chapters.append(href_to_html[href])
                chapter_titles.append(title)
        
        # Process each chapter from HTML
        processed_sections = []
        chapter_chunks = []
        
        for index, chapter_html in enumerate(tqdm(chapters, desc="Parsing", unit="sec", leave=False)):
            processed, chunks = self._process_chapter(chapter_html, index, is_html=True)
            processed_sections.append(processed)
            chapter_chunks.append(chunks)
        
        # Convert to markdown for raw output only
        markdown_chapters = [md(html, heading_style='ATX', strip=['xml']) for html in chapters]
        markdown_text = '\n\n'.join(markdown_chapters)
        processed_text = '\n\n'.join(processed_sections)
        return markdown_text, processed_text, chapter_chunks, chapter_titles
    



class AudioGenerator:
    """
    Generates audio from text chunks with human-like delivery.
    Works sentence by sentence on float32 audio and models:
    - Slowly drifting speaking rate (random walk, not per-sentence jumps).
    - Per-sentence voice blend variation, with a different timbre for quoted speech.
    - Breaths driven by a lung-capacity model (time since last breath, sentence length,
      paragraph starts, emotional sentences), using inhale/exhale templates that are
      level-matched to the voice and varied in pitch and length.
    - Optional non-lexical fillers ("um", "uh", "hmm") placed at natural hesitation points.
    - Punctuation- and structure-aware pauses with jitter.
    """
    BASE_SPEED = 0.96
    # Extra attenuation (dB) applied to every breath, on top of the per-breath ranges below.
    # Raise it for quieter breaths, lower it (or use 0) for louder ones.
    BREATH_EXTRA_ATTENUATION_DB = 14.0
    DISFLUENCY_RATES = {'off': 0.0, 'light': 0.05, 'medium': 0.12, 'heavy': 0.22}
    # Explicit phonemes ("[word](/phonemes/)") make the TTS voice a hesitation sound
    # instead of trying to read the letters.
    FILLERS = [
        '[um](/ˈʌm/)',
        '[uh](/ˈʌ/)',
        '[hmm](/hmˈm/)',
    ]
    ABBREVIATIONS = {
        'mr', 'mrs', 'ms', 'dr', 'prof', 'sr', 'jr', 'st', 'vs', 'etc', 'fig', 'no',
        'inc', 'ltd', 'co', 'e.g', 'i.e', 'approx', 'dept', 'est', 'vol', 'ch', 'sec',
    }
    def __init__(self, pipeline, hybrid_voice, config, voice_blender):
        self.pipeline = pipeline
        self.hybrid_voice = hybrid_voice
        self.config = config
        self.voice_blender = voice_blender
        self.sample_rate = config.sample_rate
        self.disfluency_rate = self.DISFLUENCY_RATES.get(getattr(config, 'disfluency', 'medium'), 0.12)
        self.inhales = self._load_template('inhale')
        self.exhales = self._load_template('short-exhale')
        self.speed_state = self.BASE_SPEED
        self._active_voice = hybrid_voice
        self._reset_state()
    def _reset_state(self):
        """Resets per-section delivery state."""
        self._segments = []
        self._since_breath = 0.0
        self._sentences_since_filler = 99
        self._pending_para_start = True
    # ------------------------------------------------------------------
    # Templates (breaths)
    # ------------------------------------------------------------------
    def _load_template(self, kind):
        """
        Loads a breath template as mono float32 at the TTS sample rate, trimmed and
        level-matched to the speech reference so relative breath loudness is predictable.
        Returns a list of templates (empty if the file is unavailable).
        """
        gender = 'male' if self.config.voice_type == 'male' else 'female'
        path = Path(__file__).resolve().parent / 'templates' / f'{gender}-{kind}.mp3'
        try:
            # pedalboard decodes MP3 natively, so ffmpeg is not required.
            with AudioFile(str(path)).resampled_to(self.sample_rate) as f:
                samples = f.read(f.frames).mean(axis=0).astype(np.float32)
        except Exception as e:
            log.warning(f"Could not load {path.name} ({e}). Skipping this sound.")
            return []
        samples = _trim_silence(samples, self.sample_rate, threshold_db=-45.0, keep_ms=20)
        if samples.size < int(self.sample_rate * 0.08):
            return []
        return [_normalize_rms(samples, SPEECH_RMS_DB)]
    def _make_breath(self, kind, level_range=(11.0, 17.0), shorten=1.0):
        """
        Creates a unique breath instance. Each use differs in pitch/length (+-8%),
        loudness and fade shape so no two breaths are identical.
        """
        pool = self.inhales if kind == 'inhale' else self.exhales
        if not pool:
            return None
        breath = random.choice(pool)
        # Real breaths between phrases are short: about 0.35-0.55 s for an inhale and
        # 0.2-0.35 s for a small exhale. The templates are longer, so fit them to a random
        # target length by cropping around the loudest part, then speeding up slightly.
        low, high = (0.35, 0.55) if kind == 'inhale' else (0.20, 0.35)
        target = random.uniform(low, high) / max(shorten, 1e-3)
        target_samples = int(target * self.sample_rate)
        max_speedup = 1.25
        keep = int(target_samples * max_speedup)
        if breath.size > keep:
            window = max(1, self.sample_rate // 50)
            envelope = np.convolve(np.abs(breath), np.ones(window) / window, mode='same')
            center = int(np.argmax(envelope))
            start = min(max(0, center - keep // 2), breath.size - keep)
            breath = breath[start:start + keep]
        breath = _resample_speed(breath, max(breath.size / target_samples, 0.9))
        if kind == 'inhale':
            breath = _fade(breath, self.sample_rate, 90, 110)
        else:
            breath = _fade(breath, self.sample_rate, 40, 130)
        gain_db = random.uniform(*level_range) + self.BREATH_EXTRA_ATTENUATION_DB
        return (breath * _db_to_gain(-gain_db)).astype(np.float32)
    # ------------------------------------------------------------------
    # Buffer helpers
    # ------------------------------------------------------------------
    def _append(self, samples):
        """Adds audio to the output and advances the breath clock."""
        if samples is None or samples.size == 0:
            return
        self._segments.append(samples)
        self._since_breath += samples.size / self.sample_rate
    def _append_silence(self, milliseconds):
        self._append(_silence(self.sample_rate, milliseconds))
    def _append_breath(self, kind, gap_before=(40, 100), gap_after=(30, 80), **kwargs):
        """Adds a breath surrounded by short gaps and resets the breath clock."""
        breath = self._make_breath(kind, **kwargs)
        if breath is None:
            return False
        self._append_silence(random.randint(*gap_before))
        self._append(breath)
        self._append_silence(random.randint(*gap_after))
        self._since_breath = 0.0
        return True
    @staticmethod
    def _get_jittered_pause(base_milliseconds, jitter_range):
        """Adds random variation to a pause so rhythm is never mechanical."""
        return base_milliseconds + random.randint(-jitter_range, jitter_range)
    # ------------------------------------------------------------------
    # Text planning
    # ------------------------------------------------------------------
    def _split_sentences(self, text):
        """Splits a line into sentences, avoiding abbreviations and initials."""
        boundary = re.compile(r"([.!?…]+[\"”’')\]]*)\s+(?=[\"“‘'(\[]?[A-Z0-9])")
        sentences = []
        start = 0
        for match in boundary.finditer(text):
            candidate = text[start:match.end(1)]
            last_word = re.findall(r"([A-Za-z.]+)\.$", candidate)
            if last_word:
                token = last_word[0].lower().strip('.')
                if token in self.ABBREVIATIONS or (len(token) == 1 and token.isalpha()):
                    continue
            sentences.append(candidate)
            start = match.end()
        sentences.append(text[start:])
        return sentences
    def _plan_units(self, chunk_text):
        """
        Breaks a chunk into sentence units annotated with paragraph/heading structure.
        A chunk ending in a blank line means the next chunk starts a new paragraph.
        """
        ends_paragraph = bool(re.search(r'\n\s*\n\s*$', chunk_text))
        units = []
        for paragraph in re.split(r'\n\s*\n', chunk_text):
            paragraph_units = []
            for line in paragraph.split('\n'):
                line = line.strip()
                if not line:
                    continue
                sentences = [s.strip() for s in self._split_sentences(line) if s.strip()]
                for sentence in sentences:
                    stripped = sentence.rstrip(CLOSING_CHARS)
                    last = stripped[-1:]
                    is_terminal = last in tuple(TERMINAL_CHARS)
                    is_heading = (
                        len(sentences) == 1
                        and not is_terminal
                        and last not in (',', ';', ':', '')
                        and len(sentence.split()) <= 14
                    )
                    paragraph_units.append({
                        'text': sentence, 'heading': is_heading,
                        'para_start': False, 'para_end': False,
                    })
            if paragraph_units:
                paragraph_units[0]['para_start'] = True
                paragraph_units[-1]['para_end'] = True
                units.extend(paragraph_units)
        if units:
            units[0]['para_start'] = units[0]['para_start'] and self._pending_para_start
            units[-1]['para_end'] = ends_paragraph
        return units
    @staticmethod
    def _find_comma_split(text):
        """Finds a comma near the middle of the sentence with enough words on both sides."""
        candidates = [m.end() for m in re.finditer(r',\s+', text)]
        valid = [
            c for c in candidates
            if len(text[:c].split()) >= 4 and len(text[c:].split()) >= 4
        ]
        if not valid:
            return None
        return min(valid, key=lambda c: abs(c - len(text) / 2))
    # ------------------------------------------------------------------
    # Prosody
    # ------------------------------------------------------------------
    def _pick_speed(self, text, is_heading):
        """
        Speaking rate follows a slow random walk around the base speed, so pace drifts
        gradually like a real narrator. Content adjusts it: short punchy sentences and
        trailing thoughts are slower, long sentences and exclamations a little quicker.
        """
        base = self.BASE_SPEED
        self.speed_state += (base - self.speed_state) * 0.2 + random.uniform(-0.015, 0.015)
        self.speed_state = min(max(self.speed_state, base - 0.05), base + 0.05)
        speed = self.speed_state
        words = len(text.split())
        stripped = text.rstrip(CLOSING_CHARS)
        if is_heading:
            speed -= 0.06
        elif '...' in text or '…' in text:
            speed -= 0.05
        elif stripped.endswith('!'):
            speed += 0.02
        if not is_heading:
            if words < 5:
                speed -= 0.03
            elif words > 30:
                speed += 0.02
        return min(max(speed, 0.8), 1.08)
    def _pause_ms(self, unit):
        """Pause after a unit, based on punctuation and paragraph structure."""
        text = unit['text'].rstrip(CLOSING_CHARS)
        last = text[-1:]
        if unit['para_end']:
            base, jitter = (1150, 150) if unit['heading'] else (950, 140)
        elif unit['heading']:
            base, jitter = 800, 120
        elif text.endswith(('...', '…')):
            base, jitter = 700, 120
        elif last in ('!', '?'):
            base, jitter = 540, 90
        elif last == '.':
            base, jitter = 470, 80
        elif last in (':', ';'):
            base, jitter = 380, 60
        else:
            base, jitter = 170, 40
        return max(60, self._get_jittered_pause(base, jitter))
    def _blend_voice(self, is_dialogue):
        """Per-sentence voice blend. Quoted speech leans toward the secondary voices."""
        try:
            voices = self.voice_blender.get_dynamic_voices(
                self.config.voices, primary_scale=0.7 if is_dialogue else 1.0
            )
            return self.voice_blender.blend(voices)
        except Exception:
            return self.hybrid_voice
    # ------------------------------------------------------------------
    # Synthesis
    # ------------------------------------------------------------------
    def _synthesize(self, text, speed, voice):
        """Runs the TTS model and returns one float32 array."""
        self._active_voice = voice
        pieces = []
        voice_arg = voice if isinstance(voice, str) else self.config.voice_1
        for _, _, audio in self.pipeline(text, voice=voice_arg, speed=speed, split_pattern=r'\n+'):
            if audio is None:
                continue
            if isinstance(audio, torch.Tensor):
                audio = audio.detach().cpu().numpy()
            pieces.append(np.asarray(audio, dtype=np.float32).reshape(-1))
        if not pieces:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(pieces)
    def _render_speech(self, text, speed, voice, level_db=0.0):
        """Synthesizes text, trims dead air, matches loudness, and smooths the edges."""
        samples = self._synthesize(text, speed, voice)
        samples = _trim_silence(samples, self.sample_rate)
        if samples.size == 0:
            return samples
        # A little level variation between sentences, as with real vocal effort.
        target = SPEECH_RMS_DB + level_db + random.uniform(-1.0, 1.0)
        samples = _normalize_rms(samples, target)
        return _fade(samples, self.sample_rate, 6, 10)
    def _render_filler(self, voice):
        """Synthesizes a soft, slightly drawn-out hesitation sound."""
        text = f"{random.choice(self.FILLERS)},"
        try:
            samples = self._render_speech(text, 0.85, voice, level_db=-4.0)
        except Exception as e:
            log.debug(f"Filler synthesis failed: {e}")
            return None
        if samples.size < int(self.sample_rate * 0.12) or samples.size > int(self.sample_rate * 1.5):
            return None
        return samples
    def _render_unit(self, unit):
        """
        Renders one sentence. May include a mid-sentence breath (very long sentences)
        or a hesitation filler. Returns (audio, breathed_mid_sentence).
        """
        text = unit['text']
        words = len(text.split())
        is_dialogue = any(q in text for q in '"“”')
        voice = self._blend_voice(is_dialogue)
        speed = self._pick_speed(text, unit['heading'])
        self._sentences_since_filler += 1
        split_at = None if unit['heading'] else self._find_comma_split(text)
        if split_at and words > 28 and self.inhales and random.random() < 0.5:
            first = self._render_speech(text[:split_at].strip(), speed, voice)
            second = self._render_speech(text[split_at:].strip(), speed, voice)
            if first.size and second.size:
                pieces = [first, _silence(self.sample_rate, random.randint(50, 100))]
                breath = self._make_breath('inhale', level_range=(14.0, 20.0), shorten=1.3)
                if breath is not None:
                    pieces += [breath, _silence(self.sample_rate, random.randint(30, 70))]
                pieces.append(second)
                return np.concatenate(pieces), breath is not None
        wants_filler = (
            not unit['heading']
            and words >= 7
            and self.disfluency_rate > 0
            and self._sentences_since_filler >= 3
            and random.random() < self.disfluency_rate * (1.5 if is_dialogue else 1.0)
        )
        if wants_filler:
            filler = self._render_filler(voice)
            if filler is not None:
                self._sentences_since_filler = 0
                if split_at:
                    first = self._render_speech(text[:split_at].strip(), speed, voice)
                    second = self._render_speech(text[split_at:].strip(), speed, voice)
                    if first.size and second.size:
                        return np.concatenate([
                            first, _silence(self.sample_rate, random.randint(80, 150)),
                            filler, _silence(self.sample_rate, random.randint(70, 130)),
                            second,
                        ]), False
                body = self._render_speech(text, speed, voice)
                if body.size:
                    return np.concatenate([
                        filler, _silence(self.sample_rate, random.randint(120, 220)), body,
                    ]), False
        return self._render_speech(text, speed, voice), False
    def _process_unit(self, unit):
        """Adds breath, speech, optional exhale, and pause for one sentence."""
        text = unit['text']
        words = len(text.split())
        emotional = text.rstrip(CLOSING_CHARS).endswith(('!', '?'))
        # Lung-capacity model: breathe at paragraph starts, after ~6-11 s of speech,
        # before long sentences, and after emotional ones.
        if self.inhales:
            needs_breath = (
                (unit['para_start'] and random.random() < 0.5)
                or self._since_breath > random.uniform(10.0, 16.0)
                or (words > 22 and self._since_breath > 6.0 and random.random() < 0.3)
                or (emotional and self._since_breath > 6.0 and random.random() < 0.2)
            )
            if needs_breath:
                self._append_breath('inhale')
        audio, breathed_mid_sentence = self._render_unit(unit)
        if audio.size == 0:
            return
        self._append(audio)
        if breathed_mid_sentence:
            self._since_breath = 0.0
        if self.exhales and words > 30 and random.random() < 0.1:
            self._append_breath('exhale', gap_before=(40, 120), gap_after=(20, 60), level_range=(13.0, 19.0))
        self._append_silence(self._pause_ms(unit))
    def generate_audio(self, text_chunks):
        """
        Generates audio for one section from its text chunks.
        Returns a mono float32 numpy array at the configured sample rate.
        """
        self._reset_state()
        original_load_voice = self.pipeline.load_voice
        def patched_load_voice(name):
            if isinstance(self._active_voice, str):
                return original_load_voice(self._active_voice)
            return self._active_voice
        self.pipeline.load_voice = patched_load_voice
        chunk_bar = tqdm(text_chunks, desc="  Chunks", unit="chunk", leave=False, position=1)
        try:
            self._append_silence(400)
            for i, chunk_text in enumerate(chunk_bar):
                if not chunk_text.strip():
                    continue
                units = self._plan_units(chunk_text)
                for unit in units:
                    try:
                        self._process_unit(unit)
                    except Exception as e:
                        log.error(f"Failed on sentence in chunk {i+1}/{len(text_chunks)}: {e}")
                        log.debug(traceback.format_exc())
                if units:
                    self._pending_para_start = units[-1]['para_end']
            self._append_silence(700)
        finally:
            chunk_bar.close()
            self.pipeline.load_voice = original_load_voice
        if not self._segments:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(self._segments)
class AudioPostProcessor:
    """Applies mastering to the generated narration and exports the final MP3."""
    TARGET_LUFS = -19.0
    PEAK_CEILING_DB = -1.5
    ROOM_TONE_DB = -62.0
    MP3_BITRATE_KBPS = 192
    def __init__(self):
        self.pedalboard = self._create_signal_chain()
        self.limiter = Pedalboard([Limiter(threshold_db=self.PEAK_CEILING_DB, release_ms=120.0)])
    def _create_signal_chain(self):
        """
        Creates the voice processing chain. Each stage is gentle: TTS output is already
        clean, so the goal is to fix its typical thin, slightly harsh character rather
        than to add effects.
        1. Subtractive EQ (rumble, mud, harshness, sibilance)
        2. Compression (even out levels while keeping dynamics)
        3. Light saturation (harmonics against digital sterility)
        4. Additive EQ (body, presence, air)
        5. Micro reverb (a trace of room so speech is not "in a void")
        Loudness normalization, room tone and the peak limiter run afterwards.
        """
        return Pedalboard([
            # Remove inaudible low-frequency rumble that wastes headroom.
            HighpassFilter(cutoff_frequency_hz=70),
            # Clear boxiness and TTS "mud".
            PeakFilter(cutoff_frequency_hz=300, gain_db=-1.5, q=1.0),
            # Soften the upper-mid harshness typical of neural vocoders.
            PeakFilter(cutoff_frequency_hz=4000, gain_db=-1.5, q=1.5),
            # Static de-esser: gentle, broad dip where sibilants concentrate.
            PeakFilter(cutoff_frequency_hz=6500, gain_db=-2.5, q=2.0),
            # Peak control, moderate ratio so speech keeps its natural dynamics.
            Compressor(threshold_db=-18.0, ratio=2.2, attack_ms=6.0, release_ms=120.0),
            # Very light saturation for warmth.
            Distortion(drive_db=1.2),
            # Slow "glue" compression for consistency between sentences.
            Compressor(threshold_db=-22.0, ratio=1.4, attack_ms=25.0, release_ms=250.0),
            # Chest/body warmth (proximity effect).
            LowShelfFilter(cutoff_frequency_hz=120, gain_db=1.5, q=0.7),
            PeakFilter(cutoff_frequency_hz=220, gain_db=1.5, q=0.8),
            # Intelligibility and presence.
            PeakFilter(cutoff_frequency_hz=2800, gain_db=1.5, q=0.8),
            # The TTS output is 24 kHz (12 kHz bandwidth); add air below that limit.
            HighShelfFilter(cutoff_frequency_hz=8000, gain_db=1.5),
            # Tiny room, barely audible, glues breaths and speech together.
            Reverb(room_size=0.08, damping=0.8, wet_level=0.02, dry_level=0.98),
        ])
    def _normalize_loudness(self, audio, sample_rate):
        """Normalizes integrated loudness to the audiobook target (about -19 LUFS)."""
        gain_db = None
        if pyln is not None:
            try:
                meter = pyln.Meter(sample_rate)
                loudness = meter.integrated_loudness(audio.T.astype(np.float64))
                if np.isfinite(loudness):
                    gain_db = self.TARGET_LUFS - loudness
            except Exception as e:
                log.debug(f"LUFS measurement failed ({e}); using RMS fallback.")
        if gain_db is None:
            gain_db = self.TARGET_LUFS - _rms_db(audio)
        gain_db = max(-20.0, min(20.0, gain_db))
        return (audio * _db_to_gain(gain_db)).astype(np.float32)
    def _add_room_tone(self, audio, sample_rate):
        """
        Mixes in very quiet low-passed noise. Real recordings never contain digital
        silence, and perfectly silent gaps make synthetic speech sound artificial.
        """
        noise = np.random.randn(1, audio.shape[1]).astype(np.float32)
        noise = Pedalboard([LowpassFilter(cutoff_frequency_hz=2500)])(noise, sample_rate)
        noise = _normalize_rms(noise[0], self.ROOM_TONE_DB)
        return (audio + noise[np.newaxis, :]).astype(np.float32)
    def process_audio(self, input_path, output_path):
        """
        Applies the mastering chain to the raw audio file and exports the final MP3.
        Returns dictionary containing audio metadata (duration, file size, format info).
        """
        with AudioFile(str(input_path)) as f:
            audio = f.read(f.frames)
            sample_rate = f.samplerate
        if audio.shape[0] > 1:
            audio = audio.mean(axis=0, keepdims=True)
        processed_audio = self.pedalboard(audio, sample_rate)
        processed_audio = self._normalize_loudness(processed_audio, sample_rate)
        processed_audio = self._add_room_tone(processed_audio, sample_rate)
        processed_audio = self.limiter(processed_audio, sample_rate)
        with AudioFile(
            str(output_path), 'w', sample_rate, processed_audio.shape[0],
            quality=self.MP3_BITRATE_KBPS
        ) as f:
            f.write(processed_audio)
        duration_seconds = processed_audio.shape[1] / sample_rate
        file_size_mb = os.path.getsize(output_path) / (1024 * 1024)
        metadata = {
            "duration_seconds": duration_seconds,
            "duration_formatted": self._format_duration(duration_seconds),
            "file_size_mb": file_size_mb,
            "sample_rate": sample_rate,
            "channels": processed_audio.shape[0],
            "bit_depth": 16,
            "format": "MP3"
        }
        return metadata
    def _format_duration(self, seconds):
        """Formats duration in seconds to HH:MM:SS format."""
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
class AudiobookPipeline:
    """Main orchestrator for the complete audiobook generation workflow."""
    
    def __init__(self, args, output_directory, voice_type):
        self.args = args
        self.config = AudiobookConfig(output_directory, voice_type, getattr(args, 'voices', None))
        self.config.disfluency = getattr(args, 'disfluency', 'medium')
        self._initialize_models()
    
    def _initialize_models(self):
        """Sets up all required models and services for the pipeline."""
        log.info("Initializing models...")
        
        # Determine compute device.
        if torch.cuda.is_available():
            self.device = 'cuda'
        else:
            self.device = 'cpu'
        log.info(f"Using device: {self.device}")
        
        # Initialize Kokoro TTS pipeline.
        self.tts_pipeline = KPipeline(lang_code='a', device=self.device)
        
        # Create voice blender for dynamic blending.
        voice_blender = VoiceBlender(self.tts_pipeline, self.device)
        
        # Create hybrid voice by blending two voice profiles with 60/40 ratio.
        self.hybrid_voice = voice_blender.blend_voices(self.config.voices)
        
        # Store voice blender for use in audio generation.
        self.voice_blender = voice_blender
    
    def _save_artifacts(self, markdown_text, processed_text, text_chunks):
        """Saves intermediate processing artifacts if requested by user."""
        if not self.args.keep_artifacts:
            return
        
        raw_output_path = self.config.temp_dir / 'raw.md'
        with open(raw_output_path, 'w', encoding='utf-8') as file:
            file.write(markdown_text)
        log.info(f"Saved raw extract to: {raw_output_path}")
        
        processed_output_path = self.config.temp_dir / 'processed.txt'
        with open(processed_output_path, 'w', encoding='utf-8') as file:
            file.write(processed_text)
        log.info(f"Saved processed text to: {processed_output_path}")
        
        chunks_output_path = self.config.temp_dir / 'chunks.txt'
        with open(chunks_output_path, 'w', encoding='utf-8') as file:
            for index, chunk in enumerate(text_chunks):
                file.write(f"--- Chunk {index+1} ---\n{chunk}\n\n")
        log.info(f"Saved processed chunks to: {chunks_output_path}")
    
    def run(self):
        """Executes the complete audiobook generation pipeline."""
        text_processor = TextProcessor()
        
        log.info("Extracting text...")
        try:
            if self.args.filename.lower().endswith('.md'):
                markdown_text, processed_text, chapter_chunks, chapter_titles = text_processor.extract_and_chunk_markdown(
                    self.args.filename
                )
            else:
                markdown_text, processed_text, chapter_chunks, chapter_titles = text_processor.extract_and_chunk_epub(
                    self.args.filename,
                    self.args.start_chapter,
                    self.args.end_chapter
                )
        except Exception as e:
            log.error(f"Text extraction failed: {e}")
            log.debug(traceback.format_exc())
            sys.exit(1)
        
        all_chunks = [chunk for chunks in chapter_chunks for chunk in chunks]
        total_chunks = len(all_chunks)
        self._save_artifacts(markdown_text, processed_text, all_chunks)
        
        audio_generator = AudioGenerator(self.tts_pipeline, self.hybrid_voice, self.config, self.voice_blender)
        post_processor = AudioPostProcessor()
        
        total_chapters = len(chapter_chunks)
        log.info(f"Starting generation: {total_chapters} sections, {total_chunks} total chunks")
        SystemMonitor.log_status(self.config.output_dir)
        
        # ETA tracking with exponential moving average
        ema_seconds_per_chunk = None
        ema_alpha = 0.3
        chunks_completed = 0
        pipeline_start = time.time()
        
        # CPU worker pool for parallel post-processing while GPU generates next section
        cpu_workers = min(4, max(1, (psutil.cpu_count(logical=False) or 2) - 1))
        log.info(f"Post-processing workers: {cpu_workers}")
        post_futures = []
        
        chapter_bar = tqdm(total=total_chapters, desc="Sections", unit="sec", position=0)
        
        with ThreadPoolExecutor(max_workers=cpu_workers) as executor:
            for index, chunks in enumerate(chapter_chunks):
                chapter_title = chapter_titles[index] if index < len(chapter_titles) else f"Chapter_{index+1}"
                kebab_title = re.sub(r'[^\w\s-]', '', chapter_title).strip().lower().replace(' ', '-')
                safe_title = f"{index}-{kebab_title}"
                
                chapter_bar.set_postfix_str(f"{chapter_title[:40]}")
                chapter_start = time.time()
                
                try:
                    chapter_audio = audio_generator.generate_audio(chunks)
                    
                    raw_path = self.config.temp_dir / f'{safe_title}_raw.wav'
                    self._write_raw_audio(chapter_audio, raw_path)
                    
                    # Submit post-processing to CPU thread pool
                    output_file = self.config.output_dir / f'{safe_title}.mp3'
                    future = executor.submit(
                        self._post_process_section,
                        post_processor, raw_path, output_file
                    )
                    post_futures.append((future, output_file, len(chunks), chapter_start))
                    
                except Exception as e:
                    log.error(f"Failed to generate '{chapter_title}': {e}")
                    log.debug(traceback.format_exc())
                    chunks_completed += len(chunks)
                
                # Drain completed futures without blocking
                still_pending = []
                for fut, out_file, n_chunks, ch_start in post_futures:
                    if fut.done():
                        try:
                            audio_metadata = fut.result()
                        except Exception as e:
                            log.error(f"Post-processing failed for {out_file.name}: {e}")
                            chapter_bar.update(1)
                            chunks_completed += n_chunks
                            continue
                        
                        chapter_elapsed = time.time() - ch_start
                        spc = chapter_elapsed / max(n_chunks, 1)
                        if ema_seconds_per_chunk is None:
                            ema_seconds_per_chunk = spc
                        else:
                            ema_seconds_per_chunk = ema_alpha * spc + (1 - ema_alpha) * ema_seconds_per_chunk
                        
                        chunks_completed += n_chunks
                        chunks_remaining = total_chunks - chunks_completed
                        eta_seconds = (ema_seconds_per_chunk or 0) * chunks_remaining
                        
                        chapter_bar.update(1)
                        tqdm.write(
                            f"  done {out_file.name} | "
                            f"{audio_metadata['duration_formatted']} | "
                            f"{audio_metadata['file_size_mb']:.1f} MB | "
                            f"ETA: {self._format_duration(eta_seconds)}"
                        )
                    else:
                        still_pending.append((fut, out_file, n_chunks, ch_start))
                post_futures = still_pending
                
                # Log system health every 5 sections
                if (index + 1) % 5 == 0:
                    SystemMonitor.log_status(self.config.output_dir)
            
            # Wait for remaining post-processing futures
            for fut, out_file, n_chunks, ch_start in post_futures:
                try:
                    audio_metadata = fut.result()
                except Exception as e:
                    log.error(f"Post-processing failed for {out_file.name}: {e}")
                    chapter_bar.update(1)
                    chunks_completed += n_chunks
                    continue
                
                chapter_elapsed = time.time() - ch_start
                spc = chapter_elapsed / max(n_chunks, 1)
                if ema_seconds_per_chunk is None:
                    ema_seconds_per_chunk = spc
                else:
                    ema_seconds_per_chunk = ema_alpha * spc + (1 - ema_alpha) * ema_seconds_per_chunk
                
                chunks_completed += n_chunks
                chunks_remaining = total_chunks - chunks_completed
                eta_seconds = (ema_seconds_per_chunk or 0) * chunks_remaining
                
                chapter_bar.update(1)
                tqdm.write(
                    f"  done {out_file.name} | "
                    f"{audio_metadata['duration_formatted']} | "
                    f"{audio_metadata['file_size_mb']:.1f} MB | "
                    f"ETA: {self._format_duration(eta_seconds)}"
                )
        
        chapter_bar.close()
        
        total_elapsed = time.time() - pipeline_start
        log.info(f"Complete: {total_chapters} section(s) in {self._format_duration(total_elapsed)}")
        log.info(f"Output: {self.config.output_dir}")
        SystemMonitor.log_status(self.config.output_dir)
        if self.args.keep_artifacts:
            log.info(f"Artifacts: {self.config.temp_dir}")
    
    def _write_raw_audio(self, samples, path):
        """Writes the generated float32 narration to a 32-bit float WAV (no int16 quantization)."""
        if samples.size == 0:
            raise ValueError("No audio was generated for this section")
        with AudioFile(str(path), 'w', self.config.sample_rate, 1, bit_depth=32) as f:
            f.write(samples.reshape(1, -1).astype(np.float32))
    def _post_process_section(self, post_processor, raw_path, output_file):
        """Runs pedalboard + MP3 export in a thread pool worker."""
        audio_metadata = post_processor.process_audio(raw_path, output_file)
        if not self.args.keep_artifacts:
            try:
                os.remove(raw_path)
            except OSError:
                pass
        return audio_metadata
    
    @staticmethod
    def _format_duration(seconds):
        """Formats duration in seconds to HH:MM:SS format."""
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def print_toc(filename):
    """Prints table of contents with indexes."""
    book = epub.read_epub(filename)
    processor = TextProcessor()
    flat_toc = processor._flatten_toc(book.toc)
    
    # Deduplicate by href
    seen = set()
    entries = []
    for title, href in flat_toc:
        if href not in seen:
            seen.add(href)
            entries.append(title)
    
    print("\n=== Table of Contents ===")
    for index, title in enumerate(entries):
        print(f"{index}: {title}")
    print()


def parse_arguments():
    """Parses and validates command-line arguments for the audiobook generator."""
    parser = argparse.ArgumentParser(description='Process EPUB files for text-to-speech with Audio Engineering')
    parser.add_argument('filename', help='EPUB file to process')
    parser.add_argument('--output-dir', default='output_audio', help='Output directory for generated files')
    parser.add_argument('--voice-type', choices=['male', 'female'], default='female', help='Voice gender for narration')
    parser.add_argument('--start-chapter', type=str, help='Starting chapter index')
    parser.add_argument('--end-chapter', type=str, help='Ending chapter index')
    parser.add_argument('--voices', help="Custom voice blend, e.g. 'af_heart:0.6,af_bella:0.4' (weights optional). Overrides the default blend for --voice-type")
    parser.add_argument('--disfluency', choices=['off', 'light', 'medium', 'heavy'], default='medium', help="Amount of spoken fillers (um, uh, hmm) added to narration; 'off' reads the text as written")
    parser.add_argument('--keep-artifacts', action='store_true', help='Retain intermediate files (raw markdown, processed text, raw audio)')
    parser.add_argument('--extract-only', action='store_true', help='Extract text artifacts only, no audio generation')
    parser.add_argument('--print-toc', action='store_true', help='Print table of contents with indexes and exit')
    args = parser.parse_args()
    
    if not args.filename.lower().endswith(('.epub', '.md')):
        log.error("Unsupported format. Please provide an .epub or .md file.")
        sys.exit(1)
    
    if args.print_toc:
        if args.filename.lower().endswith('.epub'):
            print_toc(args.filename)
        else:
            log.error("--print-toc is only supported for EPUB files.")
        sys.exit(0)
    
    return args


def extract_only(args):
    """Extracts text artifacts without generating audio."""
    config = AudiobookConfig(args.output_dir, args.voice_type)
    text_processor = TextProcessor()

    if args.filename.lower().endswith('.md'):
        markdown_text, processed_text, chapter_chunks, chapter_titles = text_processor.extract_and_chunk_markdown(
            args.filename
        )
    else:
        markdown_text, processed_text, chapter_chunks, chapter_titles = text_processor.extract_and_chunk_epub(
            args.filename, args.start_chapter, args.end_chapter
        )

    all_chunks = [chunk for chunks in chapter_chunks for chunk in chunks]

    raw_output_path = config.temp_dir / 'raw.md'
    with open(raw_output_path, 'w', encoding='utf-8') as f:
        f.write(markdown_text)
    log.info(f"Saved raw extract to: {raw_output_path}")

    processed_output_path = config.temp_dir / 'processed.txt'
    with open(processed_output_path, 'w', encoding='utf-8') as f:
        f.write(processed_text)
    log.info(f"Saved processed text to: {processed_output_path}")

    chunks_output_path = config.temp_dir / 'chunks.txt'
    with open(chunks_output_path, 'w', encoding='utf-8') as f:
        for index, chunk in enumerate(all_chunks):
            f.write(f"--- Chunk {index+1} ---\n{chunk}\n\n")
    log.info(f"Saved processed chunks to: {chunks_output_path}")


def main():
    """Entry point for the audiobook generation application."""
    args = parse_arguments()

    if args.extract_only:
        extract_only(args)
        return

    pipeline = AudiobookPipeline(args, args.output_dir, args.voice_type)
    pipeline.run()


if __name__ == '__main__':
    main()
