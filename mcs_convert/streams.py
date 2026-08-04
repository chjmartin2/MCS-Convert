"""FlatSong -> DOS performance streams, PERF chunks, and full .COM builds.

The bridge between the RCT effects engine and the proven hand-assembled DOS
players. Every compiler here consumes the SAME flattened per-sub-tick arrays
the Windows preview renders, so slides/vibrato/arpeggios land on hardware at
full sub-tick fidelity -- an effect is just literal retunes in the stream.

Stream formats (docs/RCT-FORMAT.md, byte-compatible with the v1 engines):
  * 4voice:        [nchanges][voice|level<<4, inc_lo, inc_hi, viz]* per sub-tick
  * tandy/1voice:  [count][port, value]* per sub-tick (viz as pseudo-ports)

MODE_4TONE note: the DOS 4-voice and Tandy chips physically have 3 tone voices
+ 1 noise, so a 4th TONE channel is folded onto voice 2 by priority (it sounds
whenever channel 2 is silent). The MCS export and the Windows preview keep all
four true tones.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

from . import dosplayer as D
from .audio import midi_to_freq
from .effects import _AMP_TABLES, _LEVEL_AMP, FlatSong, flatten
from .mcs.reader import tick_seconds_for
from .rct import (PERF_1VOICE, PERF_4VOICE, PERF_SBFM, PERF_TANDY, RctSong,
                  make_perf)

_ARP_FLOOR = 110.0               # 1-voice arp: octave-up below this (audio.py)


# --- chip-curve level mapping (the DOS side of the volume-curve fix) ---------
# The flattened vol arrays are 0-15 LEVELS in the source chip's own DAC law
# (FlatSong.volume_curve: AY ~3dB/step log, NES linear+mixer). Each DOS device
# maps a level to what its OWN hardware can do -- computed here at build time
# so the engines stay dumb: the SB DAC has 8 LINEAR amplitude banks, the SN
# attenuator is 2 dB/step, the OPL total-level rides the same linear 0-7 lvl.

def _amp_of(vol: int, curve: str) -> float:
    """Level 0-15 -> amplitude 0..1 through the song's chip curve."""
    return _AMP_TABLES.get(curve, _LEVEL_AMP)[max(0, min(15, vol))]


def _sb_curve_level(vol: int, curve: str) -> int:
    """Level -> the SB engine's linear DAC step (1..7; sounding never 0)."""
    if vol <= 0:
        return 0
    return max(1, min(D._SB_LEVELS - 1,
                      round(_amp_of(vol, curve) * (D._SB_LEVELS - 1))))


def _sn_attenuation(vol: int, curve: str) -> int:
    """Level -> SN76489 attenuation (2 dB per step, 15 = silent)."""
    if vol <= 0:
        return 15
    amp = _amp_of(vol, curve)
    if amp <= 0.0045:                                # below the 15x2dB floor
        return 15
    return max(0, min(15, round(-20.0 * math.log10(amp) / 2.0)))


def _fold_4tone(flat: FlatSong) -> List[Tuple[Optional[float], int, bool, str]]:
    """Channel-3 view for the 3-tone chips: the real noise channel in 3+noise
    mode, or None-silence in 4-tone mode (its notes fold onto voice 2)."""
    ch2, ch3 = flat.channels[2], flat.channels[3]
    fold = ch3.kind == "tone"
    out2, out3 = [], []
    for s in range(flat.total_subs):
        p2, p3 = ch2.pitch[s], ch3.pitch[s]
        if fold:
            if p2 is None and p3 is not None:        # ch3 borrows voice 2
                out2.append((p3, ch3.vol[s], ch3.onset[s], ch3.wave[s]))
            else:
                out2.append((p2, ch2.vol[s], ch2.onset[s], ch2.wave[s]))
            out3.append((None, 0, False, ""))
        else:
            out2.append((p2, ch2.vol[s], ch2.onset[s], ch2.wave[s]))
            out3.append((p3, ch3.vol[s], ch3.onset[s], ch3.wave[s]))
    return out2, out3


def _voice_rows(flat: FlatSong):
    """Per-voice per-sub-tick (pitch, vol, onset, wave) with 4-tone folding."""
    v2, v3 = _fold_4tone(flat)
    rows = []
    for s in range(flat.total_subs):
        row = []
        for c in (0, 1):
            ch = flat.channels[c]
            row.append((ch.pitch[s], ch.vol[s], ch.onset[s], ch.wave[s]))
        row.append(v2[s])
        row.append(v3[s])
        rows.append(row)
    return rows


# --- 4-voice PC speaker / SoundBlaster stream --------------------------------
#
# PERF v2: the note word is PITCH-CODED -- 8.8 fixed-point MIDI (so vibrato's
# cents survive), NOT a phase increment. Increments are rate-specific
# (freq*65536/Fs), and baking them froze the mix rate at save time; a pitch
# word converts to an increment for ANY rate with one table interpolation, so
# RCPLAY does that once at LOAD time for a runtime-chosen rate (the proven
# engines still eat increments, byte-identical). Standalone .COMs convert in
# Python at build time via _spk4_pitch_to_incs. Word 0 = note off.

PITCH_BASE = 24                  # 8.8 pitch words span MIDI [24, 120)
PITCH_TOP = 120


def _pitch_word(midi: float) -> int:
    """Fractional MIDI -> the stream's 8.8 pitch word (clamped, never 0)."""
    return max(PITCH_BASE * 256,
               min(PITCH_TOP * 256 - 1, round(midi * 256)))


def _hz_to_midi(hz: float) -> float:
    return 69.0 + 12.0 * math.log2(hz / 440.0)


def spk4_stream(flat: FlatSong,
                wave_ids: Optional[Dict[str, int]] = None) -> Tuple[bytes, int]:
    """(stream, total_subs) in the 4-voice engine's record format, with
    PITCH-CODED note words and per-record WAVE ids (v3). The packed byte is
    [7]=wave bit 2, [6:4]=level 0-7, [3:2]=wave bits 1:0, [1:0]=voice — the
    SB DAC picks the voice's volume bank AND waveform from it (duty
    animation, nestri, env-bass saw); the 1-bit speaker engine masks the
    voice and ignores the rest. `wave_ids` maps waveform names to bank ids
    (default: the canonical 8; .COM builds pass a per-song remap). Emits a
    record only when a voice's (pitch, level, wave) changes or it
    re-attacks. The noise voice's word encodes its LFSR clock frequency."""
    ids = D._SPK4_WAVE_IDS if wave_ids is None else wave_ids
    rows = _voice_rows(flat)
    noise = flat.channels[3].kind == "noise"
    last: List[Tuple[int, int, int]] = [(0, 0, 0)] * 4   # engines start silent
    out = bytearray()
    for s, row in enumerate(rows):
        recs = []
        for v in range(4):
            pitch, vol, onset, wave = row[v]
            wid = 0
            if pitch is None:
                word = lvl = viz = 0
            elif v == 3 and noise:
                bright = pitch >= D._DRUM_BRIGHT_MIDI
                word = _pitch_word(_hz_to_midi(
                    D._SPK4_NOISE_BRIGHT_HZ if bright
                    else D._SPK4_NOISE_DARK_HZ))
                lvl = _sb_curve_level(vol, flat.volume_curve)
                viz = D._NOISE_VIZ_P
            else:
                word = _pitch_word(pitch)
                lvl = _sb_curve_level(vol, flat.volume_curve)
                viz = D._viz_period(midi_to_freq(pitch))
                wid = ids.get(wave, 0) & 0x07
            if (word, lvl, wid) != last[v] or onset:
                recs.append((v, word, lvl, wid, viz if word else 0))
                last[v] = (word, lvl, wid)
        out.append(len(recs))
        for v, word, lvl, wid, viz in recs:
            out += bytes([(v & 0x03) | ((wid & 0x03) << 2) |
                          ((lvl & 0x07) << 4) | ((wid & 0x04) << 5),
                          word & 0xFF, (word >> 8) & 0xFF, viz & 0xFF])
    out.append(4)                                    # trailing all-off sub-tick
    for v in range(4):
        out += bytes([v, 0, 0, 0])
    return bytes(out), flat.total_subs + 1


def _spk4_pitch_to_incs(stream: bytes, fs: float) -> bytes:
    """Convert a v2 pitch-coded 4-voice stream to device-ready increments for
    `fs` (what the DOS loader does at load time, in exact math -- used to bake
    standalone .COMs at their build-time rate)."""
    out = bytearray(stream)
    i = 0
    while i < len(out):
        n = out[i]
        i += 1
        for _ in range(n):
            word = out[i + 1] | (out[i + 2] << 8)
            if word:
                freq = 440.0 * 2.0 ** ((word / 256.0 - 69.0) / 12.0)
                inc = D._spk4_inc(freq, fs)
                out[i + 1], out[i + 2] = inc & 0xFF, (inc >> 8) & 0xFF
            i += 4
    return bytes(out)


# --- 1-voice PC speaker stream -----------------------------------------------

#: the arpeggiator's target step -- ~62 Hz, the classic chiptune fusion rate.
#: The arp runs on THIS fixed clock, decoupled from song tempo, so a slow
#: ballad shimmers just like a fast tune (a 1-step-per-sub-tick arp went
#: sluggish -- a triplet, not a chord -- whenever the sub-tick grew past ~20 ms).
_ARP_STEP = 0.016
_ARP_MAX_SUBDIV = 6              # cap the finer-grid factor (bounds stream size)

#: the carousel's SALIENCE GATE. The fidelity capture keeps voices "sounding"
#: through decay tails, noise-masked drum frames, and self-arpeggiating
#: ornaments -- and a 1-bit carousel with no volume gives all of them equal
#: time, hashing the chord. A voice joins only when it is within ~10 dB of
#: the loudest sounding voice (through the song's CHIP curve, so an AY level
#: 8 at -15 dB drops out while an NES level 8 at -5 dB stays), the set is
#: capped at the most salient members (loudest, then highest), and a fresh
#: attack interrupts the cycle so the melody stays articulate.
_ARP_GATE = 0.316                # ~-10 dB of the loudest voice
_ARP_CAP = 4                     # carousel members at most


def mono_stream(flat: FlatSong, arp: bool = True,
                viz: bool = True) -> Tuple[bytes, int, float]:
    """(stream, total_ticks, tick_seconds) of [count][port,val]* beeper records.

    With `arp` the one voice cycles every sounding tone (octave-up below
    ~110 Hz) on a FIXED ~62 Hz clock, decoupled from tempo in BOTH directions:
    a slow sub-tick is subdivided into N equal slots (finer grid), a fast one
    advances the cycle only every `stride`-th sub-tick (the pick HOLDS in
    between, so those records are a single count-0 byte). Either way the step
    lands nearest ~16 ms. Note timing is never coarsened: every sub-tick still
    re-evaluates the sounding set, so onsets/releases land exactly -- stride
    only paces the cycling. (Fast songs also shrink: at 180 BPM the arp used
    to retune every 10 ms sub-tick, which bloated the stream past RCPLAY's
    heap.) Without `arp` it takes the highest note at sub-tick resolution.
    Volume is ignored (1 bit). The returned tick_seconds is the record period
    the caller must clock the stream at (= sub-tick/N)."""
    from .audio import octave_up_to_floor
    rows = _voice_rows(flat)
    noise = flat.channels[3].kind == "noise"
    sub_s = flat.subtick_seconds
    if arp:
        n_sub = max(1, min(_ARP_MAX_SUBDIV, round(sub_s / _ARP_STEP)))
        stride = max(1, round(_ARP_STEP / sub_s)) if n_sub == 1 else 1
    else:
        n_sub, stride = 1, 1
    tick_s = sub_s / n_sub
    out = bytearray()
    idx = 0
    prev_freq: Optional[float] = None

    def emit(pick: Optional[float]):
        nonlocal prev_freq
        writes: List[Tuple[int, int]] = []
        if pick is None:
            if prev_freq is not None:
                writes += D._spk_note_off()
                if viz:
                    writes.append((D._VIZ_PORT, 0))
            prev_freq = None
        else:
            freq = midi_to_freq(pick)
            if prev_freq is None:
                writes += D._spk_note_on(freq)
                if viz:
                    writes.append((D._VIZ_PORT, D._viz_period(freq)))
            elif abs(freq - prev_freq) > 0.01:
                writes += D._spk_note_change(freq)
                if viz:
                    writes.append((D._VIZ_PORT, D._viz_period(freq)))
            prev_freq = freq
        out.append(len(writes))
        for port, val in writes:
            out.extend((port & 0xFF, val & 0xFF))

    amp_tab = _AMP_TABLES.get(flat.volume_curve, _LEVEL_AMP)
    for row in rows:
        # ---- the salience gate: loud, pitched, MUSICAL voices only ----------
        cands = []                                   # (amp, pitch, onset)
        for v, (p, vol, onset, wave) in enumerate(row):
            if p is None or (v == 3 and noise):
                continue
            if not wave:                             # tone-masked noise frame:
                continue                             # drums are not chord tones
            amp = amp_tab[max(0, min(15, vol))]
            if amp > 0.0:
                cands.append((amp, p, onset))
        onset_pick = None
        if cands:
            loudest = max(a for a, _p, _o in cands)
            cands = [c for c in cands if c[0] >= loudest * _ARP_GATE]
            cands.sort(key=lambda c: (-c[0], -c[1]))  # loudest, then highest
            cands = cands[:_ARP_CAP]
            # onset interrupt: a fresh attack takes the next slot immediately
            onset_pick = next((p for _a, p, o in cands if o), None)
        tone = [p for _a, p, _o in cands]
        ups = sorted({octave_up_to_floor(round(p)) for p in tone}) if arp else None
        for _slot in range(n_sub):                   # N arp slots per sub-tick
            if not tone:
                emit(None)
            elif arp:
                if onset_pick is not None:
                    emit(float(octave_up_to_floor(round(onset_pick))))
                    onset_pick = None
                else:
                    emit(float(ups[(idx // stride) % len(ups)]))
                idx += 1
            else:
                emit(float(max(tone)))
    return bytes(out), flat.total_subs * n_sub, tick_s


# --- SoundBlaster OPL2 FM stream ---------------------------------------------

def sbfm_stream(flat: FlatSong) -> Tuple[bytes, int]:
    """(stream, total_subs) in the FM engine's record format: per sub-tick
    [nchanges][voice|lvl<<4, word_lo, word_hi, viz]* where voices 0-2 carry
    packed OPL2 note words (0 = key off) and voice 3 carries 0xBD rhythm
    register values. The OPL holds notes in hardware, so a record is only
    emitted when something CHANGES -- but a slide/vibrato changes the note
    word every sub-tick and becomes a genuine continuous retune (the key bit
    stays set, so there is no re-attack). Drums strike via clear-then-set on
    the rhythm bits, exactly like the .COM export path."""
    rows = _voice_rows(flat)
    noise = flat.channels[3].kind == "noise"
    last_word = [0, 0, 0]
    drum_on = False
    out = bytearray()
    for s, row in enumerate(rows):
        recs = []
        for v in range(3):
            pitch, vol, onset, _wave = row[v]
            word = D._opl_note_word(midi_to_freq(pitch)) if pitch is not None else 0
            if word != last_word[v] or (onset and pitch is not None):
                lvl = (_sb_curve_level(vol, flat.volume_curve)
                       if pitch is not None else 0)
                viz = D._viz_period(midi_to_freq(pitch)) if pitch is not None else 0
                recs.append((v, word, lvl, viz))
                last_word[v] = word
        pitch, vol, onset, _wave = row[3]
        if noise:
            if pitch is not None and (onset or not drum_on):
                bit = (D._OPL_HH if pitch >= D._DRUM_BRIGHT_MIDI else D._OPL_BD)
                recs.append((3, D._OPL_RHYTHM, 0, 0))          # re-arm (clear)
                recs.append((3, D._OPL_RHYTHM | bit, 0, D._NOISE_VIZ_P))
                drum_on = True
            elif pitch is None and drum_on:
                recs.append((3, D._OPL_RHYTHM, 0, 0))          # release
                drum_on = False
        out.append(len(recs))
        for v, word, lvl, viz in recs:
            out += bytes([(v & 0x0F) | ((lvl & 0x0F) << 4),
                          word & 0xFF, (word >> 8) & 0xFF, viz & 0xFF])
    # trailing all-off: key off the melodic voices, drop the rhythm bits
    out.append(4)
    for v in range(3):
        out += bytes([v, 0, 0, 0])
    out += bytes([3, D._OPL_RHYTHM, 0, 0])
    return bytes(out), flat.total_subs + 1


# --- Tandy SN76489 stream ----------------------------------------------------

def tandy_stream(flat: FlatSong, viz: bool = True) -> Tuple[bytes, int]:
    """(stream, total_subs) of [count][port,val]* records for the SN76489:
    3 tone channels with 4-bit attenuation (real volume!) + the noise channel.

    AY NOISE-IN-TONE lands on the SN's own noise generator: a shape frame
    that masks its tone SILENCES the tone voice (instead of droning the
    written pitch as a percussion-shaped blip), and the noise-flagged
    channel drives the SN noise at its attenuation and brightness. The one
    generator is shared -- the drum channel owns it when sounding, else the
    last noise-flagged tone channel (the AY's own C>B>A rule)."""
    rows = _voice_rows(flat)
    noise = flat.channels[3].kind == "noise"
    last_div = [-1] * 3
    last_att = [-1] * 4                              # [3] = the noise channel
    n_on = False
    n_bright = None
    out = bytearray()
    for s, row in enumerate(rows):
        writes: List[Tuple[int, int]] = []
        want: Optional[Tuple[int, bool, bool]] = None   # (att, bright, retrig)
        for ch in range(3):
            pitch, vol, onset, wave = row[ch]
            if pitch is None:
                if last_att[ch] != 15:
                    writes.append((D._SN76489, 0x80 | (ch << 5) | 0x10 | 0x0F))
                    last_att[ch] = 15
                    if viz:
                        writes.append((D._VIZ_PORT | ch, 0))
                last_div[ch] = -1
                continue
            # SN attenuation from the song's chip curve (2 dB per step): an
            # AY level 8 really is ~15 dB down, an NES level 8 only ~5 dB
            att = _sn_attenuation(vol, flat.volume_curve)
            nz = (flat.channels[ch].noise[s]
                  if s < len(flat.channels[ch].noise) else False)
            if nz:
                want = (att, pitch >= D._DRUM_BRIGHT_MIDI, onset)
            if not wave:                             # tone masked this frame:
                if last_att[ch] != 15:               # the noise generator (not
                    writes.append((D._SN76489,       # a pitched blip) carries it
                                   0x80 | (ch << 5) | 0x10 | 0x0F))
                    last_att[ch] = 15
                    if viz:
                        writes.append((D._VIZ_PORT | ch, 0))
                continue
            freq = midi_to_freq(pitch)
            n = D._sn_divider(freq)
            if n != last_div[ch]:
                writes.append((D._SN76489, 0x80 | (ch << 5) | (n & 0x0F)))
                writes.append((D._SN76489, (n >> 4) & 0x3F))
                last_div[ch] = n
                if viz:
                    writes.append((D._VIZ_PORT | ch, D._viz_period(freq)))
            if att != last_att[ch]:
                writes.append((D._SN76489, 0x80 | (ch << 5) | 0x10 | (att & 0x0F)))
                last_att[ch] = att
        # ---- the SN's ONE noise generator: drum channel first, then any
        # noise-in-tone request from the melodic channels
        pitch3, _vol3, onset3, _w3 = row[3]
        drum = ((0, pitch3 >= D._DRUM_BRIGHT_MIDI, onset3)
                if noise and pitch3 is not None else None)
        eff = drum or want
        if eff is not None:
            att, bright, retrig = eff
            if not n_on or bright != n_bright or retrig:
                # re-latching the control byte retriggers the LFSR: a fresh
                # attack per hit (same trick as _tandy_noise_on)
                writes.append((D._SN76489,
                               0xE0 | 0x04 | (0x00 if bright else 0x02)))
                n_bright = bright
                last_att[3] = -1                     # force the att write
                if viz:
                    writes.append((D._VIZ_PORT | 3, D._NOISE_VIZ_P))
            if att != last_att[3]:
                writes.append((D._SN76489, 0xF0 | (att & 0x0F)))
                last_att[3] = att
            n_on = True
        elif n_on:
            writes.extend(D._tandy_noise_off())
            last_att[3] = 15
            n_on = False
            if viz:
                writes.append((D._VIZ_PORT | 3, 0))
        out.append(len(writes))
        for port, val in writes:
            out += bytes([port & 0xFF, val & 0xFF])
    return bytes(out), flat.total_subs


# --- PERF chunk compilation + .COM builds ------------------------------------

def _subtick_divider(subtick_s: float) -> int:
    """PIT divider for the EXACT sub-tick period (free BPM, not the MCS grid)."""
    return max(1, min(65535, round(D._PIT_HZ * subtick_s)))


_COM_CAP = 0xFF00                # a .COM is ONE segment; DOS loads ~63.75 KB


def _truncate_ticks(stream: bytes, rec_bytes: int,
                    budget: int) -> Tuple[bytes, int]:
    """Cut a [n][rec_bytes*n]-per-tick stream at the last WHOLE tick that fits
    `budget` bytes. Returns (prefix, ticks kept)."""
    i = ticks = 0
    while i < len(stream):
        nxt = i + 1 + rec_bytes * stream[i]
        if nxt > budget:
            break
        i, ticks = nxt, ticks + 1
    return stream[:i], ticks


def _warn_truncated(kept: int, total: int, tick_s: float) -> None:
    import warnings
    warnings.warn(
        f".COM export truncated to fit the 64 KB .COM format: kept "
        f"{kept}/{total} ticks (~{kept * tick_s:.0f}s of ~{total * tick_s:.0f}s "
        f"of music). RCPLAY.COM plays the full song from the .RCT.",
        stacklevel=3)


def perf_chunks(song: RctSong, mix_rate: Optional[int] = None) -> Dict[int, bytes]:
    """Compile all three PERF streams for an RctSong (written into the file on
    save, consumed by RCPLAY.COM). Raises ValueError past the DOS size cap."""
    flat = flatten(song)
    div4 = D._spk4_div_for(mix_rate)
    fs = D._PIT_HZ / div4
    subtick_s = song.subtick_seconds                  # exact (free BPM aware)
    samps = max(1, min(65535, round(fs * subtick_s)))
    sdiv = _subtick_divider(subtick_s)

    def _sil(rec):                                   # trailing silence sub-tick,
        return bytes([len(rec)]) + b"".join(          # so auto-repeat rewinds from
            bytes([p, v]) for p, v in rec)            # a quiet state (like build_com)

    s4, t4 = spk4_stream(flat)                        # (has its own all-off tail)
    # the 1-voice arp consumes the MELODY SKELETON (no ornaments, no shape
    # pitch wobble, no drum notes) — everything else keeps the fidelity view
    s1, t1, ts1 = mono_stream(flatten(song, arp_view=True), arp=True)
    st, tt = tandy_stream(flat)
    sf, tf = sbfm_stream(flat)                        # (all-off tail too)
    return {
        # v3 = pitch-coded + per-record wave ids (canonical banks; RCPLAY
        # embeds all 8): div4/samps are the AUTHOR'S intended rate; the
        # player may convert for a different runtime-chosen rate at load
        PERF_4VOICE: make_perf(PERF_4VOICE, div4, samps, t4, s4, version=3),
        PERF_1VOICE: make_perf(PERF_1VOICE, _subtick_divider(ts1), 1, t1 + 1,
                               s1 + _sil(D._spk_note_off())),
        PERF_TANDY: make_perf(PERF_TANDY, sdiv, 1, tt + 1,
                              st + _sil(D._tandy_silence())),
        PERF_SBFM: make_perf(PERF_SBFM, sdiv, 1, tf, sf),
    }


def build_com(song: RctSong, mode: str, mix_rate: Optional[int] = None,
              text_scope: int = 0, scope: bool = False,
              foreground: bool = False, sb: bool = False,
              sb_port: int = 0x220, sb_fm: bool = False, fps=None,
              tandy_port: int = 0xC0) -> bytes:
    """RctSong -> standalone .COM via the proven engines, at full effect
    fidelity (streams compiled straight from the flattened arrays)."""
    flat = flatten(song)
    subtick_s = song.subtick_seconds                  # exact (free BPM aware)
    vis = D._vis_for(scope, text_scope)
    skip = D._draw_skip_for(vis, fps)

    if sb_fm:
        # everything sounds on the OPL2 (percussion on its rhythm section);
        # the ISR runs once per sub-tick and just writes register changes
        stream, total = sbfm_stream(flat)
        waves = [w for ch in flat.channels for w in ch.wave
                 if w and ch.kind == "tone"]
        wf = max(set(waves), key=waves.count) if waves else "square"
        com = D._assemble_spk4(_subtick_divider(subtick_s), 1, total, stream, vis,
                               skip, b"", False, True, sb_port,
                               D._sb_wave_bank(wf), wf, True)
        if len(com) > _COM_CAP:                       # truncate, don't refuse
            tail, body = stream[-17:], stream[:-17]   # (17 = the all-off tick)
            keep, kept = _truncate_ticks(
                body, 4, _COM_CAP - (len(com) - len(stream)) - 17)
            _warn_truncated(kept + 1, total, subtick_s)
            com = D._assemble_spk4(_subtick_divider(subtick_s), 1, kept + 1,
                                   keep + tail, vis, skip, b"", False, True,
                                   sb_port, D._sb_wave_bank(wf), wf, True)
        return com
    if mode == "4voice":
        if foreground:
            fs_fg = float(mix_rate) if mix_rate else D._FG_FS
            stream, total = spk4_stream(flat)
            stream = _spk4_pitch_to_incs(stream, fs_fg)
            com = D._assemble_spk4_fg(_subtick_divider(subtick_s), total,
                                      stream, fs_fg)
            if len(com) > _COM_CAP:
                tail, body = stream[-17:], stream[:-17]
                keep, kept = _truncate_ticks(
                    body, 4, _COM_CAP - (len(com) - len(stream)) - 17)
                _warn_truncated(kept + 1, total, subtick_s)
                com = D._assemble_spk4_fg(_subtick_divider(subtick_s), kept + 1,
                                          keep + tail, fs_fg)
            return com
        div = D._spk4_div_for(mix_rate)
        fs = D._PIT_HZ / div
        wave_table, scope_wave, wave_ids = b"", "square", None
        if sb:
            waves = [w for ch in flat.channels for w in ch.wave
                     if w and ch.kind == "tone"]
            scope_wave = max(set(waves), key=waves.count) if waves else "square"
            # a per-song bank: only the waveforms this song sounds, with the
            # stream's wave ids remapped onto it (RCPLAY carries all 8;
            # a .COM shouldn't spend 16 KB when the song uses two)
            used: List[str] = []
            for w in waves:
                cw = "square" if w == "pulse50" else w
                if cw in D._SPK4_WAVE_IDS and cw not in used:
                    used.append(cw)
            used = used[:8] or ["square"]
            wave_ids = {w: i for i, w in enumerate(used)}
            wave_ids["pulse50"] = wave_ids.get("square", 0)
            wave_table = b"".join(D._sb_wave_bank(w) for w in used)
        stream, total = spk4_stream(flat, wave_ids=wave_ids)
        stream = _spk4_pitch_to_incs(stream, fs)      # bake at the build rate
        samps = max(1, min(65535, round(fs * subtick_s)))
        com = D._assemble_spk4(div, samps, total, stream, vis, skip, b"",
                               False, sb, sb_port, wave_table, scope_wave, False)
        if len(com) > _COM_CAP:
            tail, body = stream[-17:], stream[:-17]
            keep, kept = _truncate_ticks(
                body, 4, _COM_CAP - (len(com) - len(stream)) - 17)
            _warn_truncated(kept + 1, total, subtick_s)
            com = D._assemble_spk4(div, samps, kept + 1, keep + tail, vis,
                                   skip, b"", False, sb, sb_port, wave_table,
                                   scope_wave, False)
    elif mode in ("tandy", "1voice"):
        if mode == "tandy":
            stream, total = tandy_stream(flat)
            tick_s = subtick_s
        else:                                         # arp on its own ~62 Hz clock,
            stream, total, tick_s = mono_stream(     # fed the melody skeleton
                flatten(song, arp_view=True), arp=True)
        sil = D._tandy_silence() if mode == "tandy" else D._spk_note_off()
        sil_bytes = bytes([len(sil)]) + b"".join(bytes([p, v]) for p, v in sil)
        com = D._assemble(_subtick_divider(tick_s), 1, total + 1, sil_bytes,
                          stream + sil_bytes, vis, skip, tandy_port=tandy_port)
        if len(com) > _COM_CAP:
            keep, kept = _truncate_ticks(
                stream, 2,
                _COM_CAP - (len(com) - len(stream) - len(sil_bytes))
                - len(sil_bytes))
            _warn_truncated(kept + 1, total + 1, tick_s)
            com = D._assemble(_subtick_divider(tick_s), 1, kept + 1, sil_bytes,
                              keep + sil_bytes, vis, skip,
                              tandy_port=tandy_port)
    else:
        raise ValueError(f"unknown .COM mode {mode!r}")
    return com
