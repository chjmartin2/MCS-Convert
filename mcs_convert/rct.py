"""The .RCT (RetroComputerist Tracker) native format — read, write, validate.

Chunk-based little-endian binary holding BOTH the editable song (patterns,
order, instruments, ornaments) AND precompiled per-target performance streams,
so dumb players (RCPLAY.COM on an 8088) never interpret patterns. The full
byte-level spec lives in docs/RCT-FORMAT.md; this module is its one
implementation and must round-trip byte-exactly.

Layers above:
  * effects.py flattens an RctSong to per-sub-tick freq/vol arrays (the one
    semantics authority for effects);
  * exporters compile those into the PERF streams and the .MCS/.COM/WAV
    outputs;
  * the RCTracker UI edits RctSong directly.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Dict, List, Optional

MAGIC = b"RCT!"
VERSION = 1

#: channel modes
MODE_4TONE = 0                   # four tone channels
MODE_3TONE_NOISE = 1             # three tone + one noise channel

#: per-song volume curve (header byte 11): how level 0-15 maps to amplitude.
#: "log" = the AY-3-8910's ~3dB/step logarithmic DAC (PT3/AY imports, and the
#: default for legacy files and hand-authored songs); "nes" = the 2A03's
#: linear DAC through its mildly-compressing mixer (NSF imports).
VOLUME_CURVES = ("log", "nes")

#: header target hints (what the song was authored for)
TARGET_HINTS = ("any", "mcs", "tandy", "1voice", "4voice", "sb", "sbfm")

#: PERF chunk targets (DOS playback engines). The SoundBlaster DAC has no id
#: of its own: it consumes the 4voice stream (same records, the level nibble
#: is its per-note volume). SBFM carries packed OPL2 note words instead of
#: phase increments, at one record set per sub-tick.
PERF_TANDY, PERF_1VOICE, PERF_4VOICE, PERF_SBFM = 1, 2, 3, 4
PERF_TARGETS = {PERF_TANDY: "tandy", PERF_1VOICE: "1voice",
                PERF_4VOICE: "4voice", PERF_SBFM: "sbfm"}

#: instrument waveform ids ("saw" is the AY envelope-bass timbre — the hardware
#: envelope generator run at audio rate; appended so older indices are stable)
WAVEFORM_IDS = ("square", "pulse12", "pulse25", "pulse50", "pulse75",
                "triangle", "nestri", "sine", "saw")

#: SHAP sequence kinds, by wire id (index in this tuple). Each is a per-FRAME
#: table (the shape clock, NOT the tempo grid — see RctShape.fps):
#:   volume     0-15, scales the channel volume
#:   pulsew     0-255 pulse width, 128 = square (SID PWM sweeps need continuity)
#:   arp        signed semitones (absolute offsets, or accumulating when
#:              the shape's arp_relative flag is set)
#:   pitch      signed cents (detune/slides baked per-frame)
#:   noisemode  chip noise mode byte (LFSR short/long, POKEY distortion, ...)
#:   noiseper   signed offset added to the channel's noise period
#:   mix        bit0 tone on, bit1 noise on, bit2 hardware envelope on
#:   wavesel    0-15 = WAVEFORM_IDS index; 0x80|n = the shape's wavetable n
#:   cutoff     0-255 log-mapped filter cutoff (SID)
#:   resonance  0-15 filter resonance (SID)
SHAPE_SEQ_KINDS = ("volume", "pulsew", "arp", "pitch", "noisemode",
                   "noiseper", "mix", "wavesel", "cutoff", "resonance")
_SEQ_SIGNED = {"arp", "noiseper"}      # s8 kinds
_SEQ_WIDE = {"pitch"}                  # s16 kinds

#: mix sequence bits
SHAPE_MIX_TONE, SHAPE_MIX_NOISE, SHAPE_MIX_ENV = 1, 2, 4

#: SHAP shape types. PCM is RESERVED for future sample instruments (MOD, PCE
#: DDA, POKEY volume-DAC): payload would be 8-bit mono PCM + loop points,
#: playable by the SB NATIVE engine (XT-feasible via table-mixing à la
#: ModMaster). Not implemented yet — writers must reject it.
SHAPE_MACRO, SHAPE_PCM = 0, 1

#: effect numbers (cell fx byte) and their tracker display letters.
#: Gxy GATE: while the note sounds, x sub-ticks ON then y sub-ticks OFF,
#: repeating — the PT3 "vibrato" effect is really this on/off channel gate.
FX_NONE, FX_ARP, FX_SLIDE_UP, FX_SLIDE_DOWN, FX_PORTA, FX_VIBRATO, \
    FX_VOLSLIDE, FX_CUT, FX_DELAY, FX_ORNAMENT, FX_SPEED, FX_BREAK, \
    FX_GATE = range(13)
FX_LETTERS = "-A1234VCDOFBG"     # index by fx number; '-' = none

NOTE_OFF = 97                    # cell note value for === (key off)
NOTE_MAX = 96                    # 1..96 = C-0..B-7 (midi = note + 11)

_MAX_STREAM = 448 * 1024         # PERF cap: RCPLAY loads streams into FAR
#                                  memory (CS+128 KB up to the top of the
#                                  conventional 640 KB), so the bound is what a
#                                  worst-case DOS box can actually hold


def note_to_midi(note: int) -> int:
    """Cell note value (1-96) -> MIDI (12-107)."""
    return note + 11


def midi_to_note(midi: int) -> int:
    """MIDI -> cell note value, clamped into the tracker's 8 octaves."""
    return max(1, min(NOTE_MAX, midi - 11))


def note_name(note: int) -> str:
    """Display name for a cell note value: 'C-4', 'D#3', '===' or '...'."""
    if note == 0:
        return "..."
    if note == NOTE_OFF:
        return "==="
    names = ("C-", "C#", "D-", "D#", "E-", "F-", "F#", "G-", "G#", "A-", "A#", "B-")
    n = note - 1
    return f"{names[n % 12]}{n // 12}"


@dataclass
class RctCell:
    """One pattern cell: note / instrument / volume / effect+param."""
    note: int = 0                # 0 empty, 1-96 pitch, 97 note-off
    inst: int = 0                # 0 keep, 1-15
    vol: int = 0                 # 0 keep, 1-16 => volume 0-15
    fx: int = FX_NONE
    param: int = 0

    def pack(self) -> bytes:
        return bytes([self.note, self.inst, self.vol, self.fx, self.param])

    @classmethod
    def unpack(cls, b: bytes) -> "RctCell":
        return cls(b[0], b[1], b[2], b[3], b[4])

    @property
    def empty(self) -> bool:
        return not (self.note or self.inst or self.vol or self.fx or self.param)


@dataclass
class RctPattern:
    """rows x 4 channels of cells."""
    rows: int = 32
    cells: List[List[RctCell]] = field(default_factory=list)   # [row][channel]

    def __post_init__(self):
        while len(self.cells) < self.rows:
            self.cells.append([RctCell() for _ in range(4)])

    def cell(self, row: int, ch: int) -> RctCell:
        return self.cells[row][ch]


@dataclass
class RctInstrument:
    name: str = "square"
    waveform: str = "square"     # one of WAVEFORM_IDS
    volume: int = 15             # default volume 0-15
    ornament: int = 0            # default ornament index (0 = none)
    shape: int = 0               # SHAP index (0 = none): per-frame envelopes


@dataclass
class RctShapeSeq:
    """One per-frame sequence inside a shape (kind names: SHAPE_SEQ_KINDS)."""
    values: List[int] = field(default_factory=list)
    loop: int = -1               # restart index at the end; -1 = hold last value
    release: int = -1            # jump here on note-off; -1 = none (reserved:
    #                              the flattener honors loop today, release when
    #                              NES capture lands)


@dataclass
class RctShape:
    """A SHAP instrument shape: per-frame macro tables (FamiTracker-style)
    advancing on their own fixed frame clock (`fps`), decoupled from tempo —
    the same proven pattern as the 1-voice arp clock. Covers the chip union:
    AY/NES/GB/POKEY/SID/SN (see docs + memory/future-import-formats)."""
    name: str = ""
    fps: float = 50.0            # frames per second (PAL 50 / NTSC 60 / custom)
    arp_relative: bool = False   # arp seq accumulates instead of offsetting
    wavetables: List[List[int]] = field(default_factory=list)  # each 32 x 0-15
    seqs: Dict[str, RctShapeSeq] = field(default_factory=dict)

    def seq(self, kind: str) -> Optional[RctShapeSeq]:
        return self.seqs.get(kind)


@dataclass
class RctOrnament:
    """A stored arpeggio table: semitone offset steps (PT3-style).

    `fps` is the step clock: 0 = one step per SUB-TICK (the legacy tracker
    behavior, tempo-coupled); >0 = steps advance on a FIXED frame clock
    decoupled from tempo (PT3 ornaments are authored at 50 Hz — stepping them
    per sub-tick played trills 1.3-2.3x too fast)."""
    name: str = ""
    steps: List[int] = field(default_factory=lambda: [0])   # signed semitones
    loop: int = 0                # restart index after the end; -1 = hold last
    fps: float = 0.0             # 0 = per-sub-tick; else frames per second


@dataclass
class RctSong:
    title: str = "untitled"
    author: str = ""
    comment: str = ""
    channel_mode: int = MODE_3TONE_NOISE
    target_hint: str = "4voice"
    tempo_byte0: int = 0x80      # the MCS tempo byte (the SNAP, kept in sync)
    subtick_us: int = 0          # exact sub-tick period in µs; 0 = derive from
    #                              tempo_byte0 (legacy files). This is what makes
    #                              BPM arbitrary: engines/exports use the exact
    #                              period, the MCS byte is just its nearest snap.
    speed: int = 4               # sub-ticks per row (4 = one row per 32nd)
    volume_curve: str = "log"    # VOLUME_CURVES: level->amplitude mapping
    patterns: Dict[int, RctPattern] = field(default_factory=dict)
    order: List[int] = field(default_factory=lambda: [0])
    instruments: Dict[int, RctInstrument] = field(default_factory=dict)
    ornaments: Dict[int, RctOrnament] = field(default_factory=dict)
    shapes: Dict[int, RctShape] = field(default_factory=dict)  # SHAP index -> shape
    perf: Dict[int, bytes] = field(default_factory=dict)   # PERF target -> chunk payload

    def __post_init__(self):
        if not self.patterns:
            self.patterns[0] = RctPattern()
        if not self.instruments:
            self.instruments[1] = RctInstrument()

    @property
    def channels(self) -> int:
        return 4

    @property
    def subtick_seconds(self) -> float:
        """The exact sub-tick period: the free-BPM field when set, else the
        MCS tempo byte's grid (legacy files and MCS-locked songs)."""
        if self.subtick_us:
            return self.subtick_us / 1_000_000.0
        from .mcs.reader import tick_seconds_for
        return tick_seconds_for(self.tempo_byte0) / 4.0

    @property
    def bpm(self) -> float:
        """Quarter-note BPM (a quarter is 8 ticks = 32 sub-ticks)."""
        return 60.0 / (32.0 * self.subtick_seconds)

    def set_bpm(self, bpm: float) -> None:
        """Set an ARBITRARY tempo. Stores the exact sub-tick period and keeps
        tempo_byte0 tracking the nearest MCS speed (the MCS-mode/export snap)."""
        bpm = max(20.0, min(900.0, float(bpm)))
        self.subtick_us = max(1, min(65535, round(60_000_000.0 / (32.0 * bpm))))
        self.tempo_byte0 = self.mcs_tempo_byte()

    def mcs_tempo_byte(self) -> int:
        """The MCS tempo byte whose grid is closest to the exact tempo."""
        from .mcs.reader import tick_seconds_for
        tick = self.subtick_seconds * 4.0
        return min((0x77 + 3 * s for s in range(10)),
                   key=lambda b: abs(tick_seconds_for(b) - tick))

    def channel_kind(self, ch: int) -> str:
        """'tone' or 'noise' for a channel index (0-3)."""
        return ("noise" if ch == 3 and self.channel_mode == MODE_3TONE_NOISE
                else "tone")

    def total_rows(self) -> int:
        return sum(self.patterns[p].rows for p in self.order if p in self.patterns)


# --- writing -----------------------------------------------------------------

def _pad(s: str, n: int) -> bytes:
    b = s.encode("ascii", "replace")[:n]
    return b + b"\x00" * (n - len(b))


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("<I", len(payload)) + payload


def write_rct(song: RctSong) -> bytes:
    """Serialize an RctSong (spec: docs/RCT-FORMAT.md). Deterministic output:
    chunks in a fixed order, patterns/instruments/ornaments sorted by index."""
    if not 1 <= song.speed <= 32:
        raise ValueError(f"speed must be 1-32 sub-ticks/row, not {song.speed}")
    if song.target_hint not in TARGET_HINTS:
        raise ValueError(f"unknown target hint {song.target_hint!r}")
    if not song.order:
        raise ValueError("the order list is empty")
    for i, p in enumerate(song.order):
        if p not in song.patterns:
            raise ValueError(f"order position {i} references missing pattern {p}")

    out = bytearray()
    out += MAGIC
    out += bytes([VERSION, song.channel_mode,
                  TARGET_HINTS.index(song.target_hint),
                  song.tempo_byte0, song.speed])
    out += struct.pack("<H", song.subtick_us)        # exact tempo (0 = legacy)
    curve = song.volume_curve if song.volume_curve in VOLUME_CURVES else "log"
    out += bytes([VOLUME_CURVES.index(curve)])       # level->amplitude curve
    out += bytes(4)                                  # reserved

    out += _chunk(b"SONG", _pad(song.title, 32) + _pad(song.author, 32) +
                  _pad(song.comment, 64))

    if len(song.order) > 256:
        raise ValueError("order list longer than 256 positions")
    out += _chunk(b"ORDR", struct.pack("<H", len(song.order)) +
                  bytes(song.order))

    for idx in sorted(song.patterns):
        pat = song.patterns[idx]
        if not 1 <= pat.rows <= 64:
            raise ValueError(f"pattern {idx}: rows must be 1-64, not {pat.rows}")
        body = bytearray([idx, pat.rows])
        for row in range(pat.rows):
            for ch in range(4):
                body += pat.cells[row][ch].pack()
        out += _chunk(b"PATT", bytes(body))

    for idx in sorted(song.instruments):
        ins = song.instruments[idx]
        if ins.waveform not in WAVEFORM_IDS:
            raise ValueError(f"instrument {idx}: unknown waveform {ins.waveform!r}")
        # the shape byte rides AFTER the name so pre-SHAP readers (which take
        # name at [4:20]) still parse everything they know about
        out += _chunk(b"INST", bytes([idx, WAVEFORM_IDS.index(ins.waveform),
                                      ins.volume & 0x0F, ins.ornament]) +
                      _pad(ins.name, 16) + bytes([ins.shape]))

    for idx in sorted(song.ornaments):
        orn = song.ornaments[idx]
        if not 1 <= len(orn.steps) <= 64:
            raise ValueError(f"ornament {idx}: 1-64 steps, not {len(orn.steps)}")
        loop = 0xFF if orn.loop < 0 else orn.loop
        fps = round(max(0.0, min(255.99, orn.fps)) * 256)   # 8.8, 0 = sub-tick
        out += _chunk(b"ORNM", bytes([idx, len(orn.steps), loop, 0]) +
                      struct.pack("<H", fps) +
                      bytes((s & 0xFF) for s in orn.steps))

    for idx in sorted(song.shapes):
        out += _chunk(b"SHAP", _pack_shape(idx, song.shapes[idx]))

    for target in sorted(song.perf):
        payload = song.perf[target]
        if len(payload) > _MAX_STREAM + 16:
            raise ValueError(
                f"PERF stream for {PERF_TARGETS.get(target, target)} is "
                f"{len(payload)} bytes — past the ~50 KB DOS player cap. "
                f"Shorten the song or reduce the mixing rate.")
        out += _chunk(b"PERF", payload)

    return bytes(out)


def _pack_shape(idx: int, sh: RctShape) -> bytes:
    """SHAP chunk payload: header + wavetables + sequences.

    Layout: u8 index, u8 type (SHAPE_MACRO; SHAPE_PCM reserved), u16 fps in 8.8
    fixed point, u8 flags (bit0 arp_relative), u8 n_wavetables, 2 reserved,
    name[16], n_wavetables*32 bytes (0-15 each), u8 seq_count, then per
    sequence: u8 kind_id, u8 length, u8 loop (0xFF none), u8 release (0xFF
    none), then length values (u8 / s8 / s16-LE by kind)."""
    if not 1 <= idx <= 255:
        raise ValueError(f"shape index must be 1-255, not {idx}")
    fps = round(max(1.0, min(255.99, sh.fps)) * 256)
    if len(sh.wavetables) > 15:
        raise ValueError(f"shape {idx}: at most 15 wavetables")
    body = bytearray([idx, SHAPE_MACRO])
    body += struct.pack("<H", fps)
    body += bytes([1 if sh.arp_relative else 0, len(sh.wavetables), 0, 0])
    body += _pad(sh.name, 16)
    for w, table in enumerate(sh.wavetables):
        if len(table) != 32 or any(not 0 <= v <= 15 for v in table):
            raise ValueError(f"shape {idx}: wavetable {w} must be 32 values 0-15")
        body += bytes(table)
    seqs = [(k, s) for k, s in sh.seqs.items() if s.values]
    body += bytes([len(seqs)])
    for kind, seq in seqs:
        if kind not in SHAPE_SEQ_KINDS:
            raise ValueError(f"shape {idx}: unknown sequence kind {kind!r}")
        n = len(seq.values)
        if not 1 <= n <= 255:
            raise ValueError(f"shape {idx}: {kind} needs 1-255 frames, has {n}")
        for bound, v in ((seq.loop, "loop"), (seq.release, "release")):
            if bound >= n:
                raise ValueError(f"shape {idx}: {kind} {v} {bound} >= length {n}")
        body += bytes([SHAPE_SEQ_KINDS.index(kind), n,
                       0xFF if seq.loop < 0 else seq.loop,
                       0xFF if seq.release < 0 else seq.release])
        if kind in _SEQ_WIDE:
            for v in seq.values:
                body += struct.pack("<h", max(-32768, min(32767, v)))
        elif kind in _SEQ_SIGNED:
            body += bytes((v & 0xFF) for v in seq.values)
        else:
            body += bytes(max(0, min(255, v)) for v in seq.values)
    return bytes(body)


def _parse_shape(payload: bytes) -> tuple:
    """SHAP chunk payload -> (index, RctShape)."""
    if len(payload) < 24:
        raise ValueError("SHAP chunk too short")
    idx, styp = payload[0], payload[1]
    if styp != SHAPE_MACRO:
        raise ValueError(f"SHAP type {styp} not supported (PCM is reserved)")
    (fps,) = struct.unpack_from("<H", payload, 2)
    sh = RctShape(fps=fps / 256.0, arp_relative=bool(payload[4] & 1),
                  name=_unpad(payload[8:24]))
    off = 24
    for _ in range(payload[5]):
        sh.wavetables.append([min(15, b) for b in payload[off:off + 32]])
        off += 32
    n_seqs = payload[off]
    off += 1
    for _ in range(n_seqs):
        kid, n, loop, rel = payload[off:off + 4]
        off += 4
        if kid >= len(SHAPE_SEQ_KINDS):
            raise ValueError(f"SHAP sequence kind {kid} not supported")
        kind = SHAPE_SEQ_KINDS[kid]
        if kind in _SEQ_WIDE:
            vals = [struct.unpack_from("<h", payload, off + 2 * i)[0]
                    for i in range(n)]
            off += 2 * n
        elif kind in _SEQ_SIGNED:
            vals = [b - 256 if b > 127 else b for b in payload[off:off + n]]
            off += n
        else:
            vals = list(payload[off:off + n])
            off += n
        if len(vals) != n:
            raise ValueError("SHAP sequence truncated")
        sh.seqs[kind] = RctShapeSeq(values=vals,
                                    loop=-1 if loop == 0xFF else loop,
                                    release=-1 if rel == 0xFF else rel)
    return idx, sh


def make_perf(target: int, divider: int, samps_per_sub: int, total_subs: int,
              stream: bytes, viz: bool = True, version: int = 1) -> bytes:
    """Build one PERF chunk payload (header + stream) for `write_rct`.

    Stream versions: 1 = device-ready events (ports/increments baked for the
    header's divider). 2 (4voice only) = PITCH-CODED events -- each note word
    is 8.8 fixed-point MIDI instead of a rate-specific phase increment, so
    the player converts to increments at LOAD time for a runtime-chosen mix
    rate (the header divider is the author's intended default). 3 = v2 plus
    per-record WAVE ids packed into the record byte's spare bits (the SB DAC
    picks the waveform bank per note; other engines ignore them)."""
    if target not in PERF_TARGETS:
        raise ValueError(f"unknown PERF target {target}")
    if version not in (1, 2, 3):
        raise ValueError(f"unknown PERF stream version {version}")
    if len(stream) > _MAX_STREAM:
        raise ValueError(
            f"PERF stream is {len(stream)} bytes — past the ~448 KB DOS "
            f"conventional-memory bound. Shorten the song.")
    if total_subs > 0xFFFF:
        raise ValueError(
            f"song is {total_subs} sub-ticks long — the DOS player's tick "
            f"counter is 16-bit (~18 minutes at typical tempos). Shorten it.")
    return (bytes([target, version]) +
            struct.pack("<HHH", divider, samps_per_sub, total_subs) +
            bytes([1 if viz else 0, 0, 0, 0]) +
            struct.pack("<I", len(stream)) + stream)


def parse_perf(payload: bytes) -> dict:
    """PERF chunk payload -> dict(target, version, divider, samps_per_sub,
    total_subs, viz, stream)."""
    if len(payload) < 16:
        raise ValueError("PERF chunk too short")
    target, ver = payload[0], payload[1]
    if ver not in (1, 2, 3):
        raise ValueError(f"PERF stream version {ver} not supported")
    divider, samps, total = struct.unpack_from("<HHH", payload, 2)
    viz = bool(payload[8] & 1)
    (slen,) = struct.unpack_from("<I", payload, 12)
    stream = payload[16:16 + slen]
    if len(stream) != slen:
        raise ValueError("PERF stream truncated")
    return dict(target=target, version=ver, divider=divider,
                samps_per_sub=samps, total_subs=total, viz=viz, stream=stream)


# --- reading -----------------------------------------------------------------

def _unpad(b: bytes) -> str:
    return b.split(b"\x00", 1)[0].decode("ascii", "replace")


def read_rct(data: bytes) -> RctSong:
    """Parse .RCT bytes; unknown chunk types are skipped (forward compat)."""
    if len(data) < 16 or data[:4] != MAGIC:
        raise ValueError("not an RCT file (bad magic)")
    if data[4] != VERSION:
        raise ValueError(f"RCT version {data[4]} not supported (this reads v{VERSION})")
    song = RctSong(channel_mode=data[5],
                   target_hint=TARGET_HINTS[data[6]] if data[6] < len(TARGET_HINTS)
                   else "any",
                   tempo_byte0=data[7],
                   subtick_us=struct.unpack_from("<H", data, 9)[0],
                   speed=max(1, data[8]),
                   volume_curve=VOLUME_CURVES[data[11]]
                   if data[11] < len(VOLUME_CURVES) else "log")
    song.patterns.clear()
    song.instruments.clear()

    pos = 16
    while pos + 8 <= len(data):
        kind = data[pos:pos + 4]
        (size,) = struct.unpack_from("<I", data, pos + 4)
        payload = data[pos + 8:pos + 8 + size]
        if len(payload) != size:
            raise ValueError(f"chunk {kind!r} truncated")
        pos += 8 + size

        if kind == b"SONG":
            song.title = _unpad(payload[0:32])
            song.author = _unpad(payload[32:64])
            song.comment = _unpad(payload[64:128])
        elif kind == b"ORDR":
            (count,) = struct.unpack_from("<H", payload, 0)
            song.order = list(payload[2:2 + count])
        elif kind == b"PATT":
            idx, rows = payload[0], payload[1]
            cells, off = [], 2
            for _ in range(rows):
                row = []
                for _ch in range(4):
                    row.append(RctCell.unpack(payload[off:off + 5]))
                    off += 5
                cells.append(row)
            song.patterns[idx] = RctPattern(rows=rows, cells=cells)
        elif kind == b"INST":
            song.instruments[payload[0]] = RctInstrument(
                name=_unpad(payload[4:20]),
                waveform=WAVEFORM_IDS[payload[1]]
                if payload[1] < len(WAVEFORM_IDS) else "square",
                volume=payload[2] & 0x0F, ornament=payload[3],
                shape=payload[20] if len(payload) > 20 else 0)
        elif kind == b"ORNM":
            length, loop = payload[1], payload[2]
            if len(payload) >= 6 + length:           # current layout: u16 fps
                fps = struct.unpack_from("<H", payload, 4)[0] / 256.0
                raw = payload[6:6 + length]
            else:                                    # pre-fps files
                fps, raw = 0.0, payload[4:4 + length]
            steps = [s - 256 if s > 127 else s for s in raw]
            song.ornaments[payload[0]] = RctOrnament(
                steps=steps, loop=-1 if loop == 0xFF else loop, fps=fps)
        elif kind == b"SHAP":
            sidx, shape = _parse_shape(payload)
            song.shapes[sidx] = shape
        elif kind == b"PERF":
            song.perf[payload[0]] = payload
        # unknown chunks: skipped

    if not song.patterns:
        song.patterns[0] = RctPattern()
    if not song.instruments:
        song.instruments[1] = RctInstrument()
    if not song.order:
        song.order = [min(song.patterns)]
    return song


def load(path: str) -> RctSong:
    with open(path, "rb") as fh:
        return read_rct(fh.read())


def save(path: str, song: RctSong) -> None:
    with open(path, "wb") as fh:
        fh.write(write_rct(song))
