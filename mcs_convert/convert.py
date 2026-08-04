"""Universal Song <-> RctSong conversion.

`song_to_rct` patternizes any imported Song (NSF, PT3, MCS...) into the native
tracker format: tone tracks dealt onto the 3 tone channels, noise/drums onto
channel 4, one row per 32nd-note tick (speed 4), 32-row patterns with identical
patterns deduplicated, instruments derived from the waveforms actually used.

`rct_to_universal` goes the other way for the .MCS/notation path: the flattened
performance is quantized back to tick-resolution NoteEvents (nearest semitone
per tick), so effect motion becomes what MCS can express -- and everything the
retrack/encode pipeline already does keeps working untouched.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .audio import _allocate_voices, _note_events
from .effects import flatten
from .model import NoteEvent, Song, Track
from .rct import (FX_GATE, FX_NONE, FX_ORNAMENT, FX_PORTA, FX_SLIDE_DOWN,
                  FX_SLIDE_UP, MODE_3TONE_NOISE, MODE_4TONE, NOTE_OFF,
                  RctCell, RctInstrument, RctOrnament, RctPattern, RctSong,
                  WAVEFORM_IDS, midi_to_note)

_ROWS = 32                       # pattern length: one 4/4 bar of 32nd notes


def song_to_rct(song: Song, tempo_byte0: int = 0x80,
                title: Optional[str] = None) -> RctSong:
    """Patternize a universal Song into an RctSong (speed 4: row = 32nd).

    The EXACT source tempo survives: `subtick_us` is set from the importer's
    measured tick length when it has one (PT3 frame timing, NSF fits...), so
    the .RCT plays at the true speed and the MCS byte is just its snap."""
    rct = RctSong(title=(title or song.title or "imported")[:32],
                  channel_mode=MODE_3TONE_NOISE, tempo_byte0=tempo_byte0,
                  speed=4)
    tick_s = getattr(song, "tempo_tick_seconds", 0) or 0
    if tick_s > 0:
        rct.subtick_us = max(1, min(65535, round(tick_s / 4.0 * 1_000_000)))
        rct.tempo_byte0 = rct.mcs_tempo_byte()
    rct.volume_curve = getattr(song, "volume_curve", "") or "log"
    rct.patterns.clear()
    rct.instruments.clear()

    # -- instruments: one per (waveform, shape) pair used, by usage (max 15).
    # Shapes are the importer's per-frame instrument tables (SHAP); an
    # instrument binds a base waveform to one. Overflow pairs fall back to
    # their shapeless waveform instrument.
    shapes = dict(getattr(song, "shapes", {}) or {})
    counts: Dict[Tuple[str, int], int] = {}
    for t in song.tracks:
        if getattr(t, "kind", "tone") == "tone":
            for n in t.notes:
                w = (n.waveform or t.waveform or "square")
                if w not in WAVEFORM_IDS:
                    w = "square"
                sh = (n.effects or {}).get("shape", 0)
                if sh not in shapes:
                    sh = 0
                counts[(w, sh)] = counts.get((w, sh), 0) + 1
    pairs = [k for k, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    if not pairs:
        pairs = [("square", 0)]
    inst_of: Dict[Tuple[str, int], int] = {}
    for i, (w, sh) in enumerate(pairs[:15], start=1):
        nm = (shapes[sh].name if sh and shapes[sh].name else w)[:16]
        rct.instruments[i] = RctInstrument(name=nm, waveform=w, volume=15,
                                           shape=sh)
        inst_of[(w, sh)] = i
    rct.shapes = {sh: shapes[sh] for (_w, sh) in pairs[:15] if sh}

    # -- ornaments (importer-captured arpeggio tables) ------------------------
    orns = getattr(song, "ornaments", {}) or {}
    for oi, orn in sorted(orns.items()):
        if 1 <= oi <= 255 and orn.steps:
            rct.ornaments[oi] = RctOrnament(
                name=orn.name, steps=list(orn.steps)[:64],
                loop=min(orn.loop, min(len(orn.steps), 64) - 1),
                fps=getattr(orn, "fps", 0.0))

    def _pick_inst(wave: str, sh: int) -> int:
        return (inst_of.get((wave, sh)) or inst_of.get((wave, 0)) or
                next(iter(inst_of.values())))

    # -- map tone tracks onto 3 channels; collect noise/drum hits -------------
    tone_tracks, perc = [], []
    for t in song.tracks:
        kind = getattr(t, "kind", "tone")
        if kind in ("noise", "drum"):
            for n in t.notes:
                if not n.is_rest:
                    perc.append((n.start_tick, n.midi_note))
            continue
        # each event carries its source note AND the effective waveform (a
        # note's own duty, else the track's default -- the triangle's "nestri"
        # lives on the track, not the note)
        twave = t.waveform or "square"
        tone_tracks.append(
            [(s, d, m, n, (n.waveform or twave) if n is not None else twave)
             for (s, d, m) in _note_events([n for n in t.notes if not n.percussive])
             for n in [_src(t, s, m)]])
        for n in t.notes:
            if n.percussive and not n.is_rest:
                perc.append((n.start_tick, n.midi_note))
    # Keep each SOURCE channel on its own tracker channel when they fit (the
    # usual case: NES = 2 pulse + triangle, PT3 = 3 AY voices). This preserves
    # the instrument/duty/velocity per channel -- reshuffling by pitch scrambled
    # the melody's waveform and buried it. Only when there are MORE tone voices
    # than channels do we fall back to pitch allocation (a real reduction).
    if len(tone_tracks) <= 3:
        chans = [tone_tracks[i] if i < len(tone_tracks) else [] for i in range(3)]
    else:
        src_by = {}
        for tt in tone_tracks:
            for s, d, m, n, w in tt:
                src_by[(s, m)] = (n, w)
        alloc = _allocate_voices([[e[:3] for e in tt] for tt in tone_tracks], n=3)
        chans = [[(s, d, m) + src_by.get((s, m), (None, "square"))
                  for (s, d, m) in ch] for ch in alloc]

    total_ticks = max([e[0] + e[1] for ch in chans for e in ch] +
                      [t + 1 for t, _ in perc] + [1])
    n_pats = (total_ticks + _ROWS - 1) // _ROWS
    total_ticks = n_pats * _ROWS                     # pad to whole patterns, so
    #                                                  a final-bar note-off lands
    #                                                  like every other bar's and
    #                                                  identical bars dedupe

    # -- fill a working grid of patterns, then dedupe -------------------------
    grid = [RctPattern(rows=_ROWS) for _ in range(n_pats)]

    def cell(tick: int, ch: int) -> RctCell:
        return grid[tick // _ROWS].cell(tick % _ROWS, ch)

    for ch, events in enumerate(chans):
        run_orn = 0                                  # the channel's running Oxx
        for start, dur, midi, src, eff_wave in events:
            c = cell(start, ch)
            c.note = midi_to_note(midi)
            eff = (src.effects or {}) if src is not None else {}
            sh = eff.get("shape", 0)
            c.inst = _pick_inst(eff_wave if eff_wave in WAVEFORM_IDS
                                else "square", sh if sh in rct.shapes else 0)
            if src is not None and src.velocity < 100:
                # velocity is on the 0-100 scale (100 = full) everywhere in
                # this codebase — decoding /127 here crushed every channel
                # volume below 15 by ~21%, which made full-volume lines
                # (trills at the default 15) stand out far too loud
                c.vol = max(1, min(16, round(src.velocity * 15 / 100) + 1))
            # one effect column: keep the most audible of the note's captured
            # effects (ornament chords > vibrato > slides > portamento).
            # Oxx PERSISTS on an RCT channel, so a note WITHOUT an ornament
            # must write an explicit O00 whenever one is running — otherwise
            # the first arpeggiated note infects every plain note after it
            # (i_was_made_for_lovin's hook: alternating orn/plain melody
            # notes all inherited the chord arp = right beats, wrong notes)
            if c.fx == FX_NONE:
                if eff.get("orn") in rct.ornaments:
                    c.fx, c.param = FX_ORNAMENT, eff["orn"]
                    run_orn = eff["orn"]
                elif run_orn:
                    c.fx, c.param = FX_ORNAMENT, 0   # explicit ornament OFF
                    run_orn = 0
                elif "gate" in eff:
                    # PT3 on/off channel gate, frames at 50 Hz -> sub-ticks
                    on_f, off_f = (list(eff["gate"]) + [1, 1])[:2]
                    scale = (4.0 / tick_s) / 50.0 if tick_s > 0 else 1.0
                    on_s = min(15, max(1, round(on_f * scale)))
                    off_s = min(15, max(1, round(off_f * scale)))
                    c.fx, c.param = FX_GATE, (on_s << 4) | off_s
                elif "slide" in eff:
                    step = int(eff["slide"])
                    # AY slides are PERIOD steps: positive = pitch down
                    c.fx = FX_SLIDE_DOWN if step > 0 else FX_SLIDE_UP
                    c.param = max(1, min(255, abs(step)))
                elif "porta" in eff:
                    c.fx = FX_PORTA
                    c.param = max(1, min(255, int(eff["porta"]) * 8))
            end = start + dur
            if end < total_ticks:
                off = cell(end, ch)
                if off.note == 0:                     # don't clobber a new note
                    off.note = NOTE_OFF
    seen = set()
    for tick, midi in sorted(perc):
        if tick in seen:                              # one noise hit per tick
            continue
        seen.add(tick)
        c = cell(tick, 3)
        c.note = midi_to_note(midi)
        c.inst = 1
        nxt = tick + 1
        if nxt < total_ticks and cell(nxt, 3).note == 0:
            cell(nxt, 3).note = NOTE_OFF

    # -- dedupe identical patterns via their packed bytes ---------------------
    by_bytes: Dict[bytes, int] = {}
    order: List[int] = []
    for pat in grid:
        key = b"".join(pat.cells[r][c].pack()
                       for r in range(pat.rows) for c in range(4))
        if key not in by_bytes:
            idx = len(by_bytes)
            by_bytes[key] = idx
            rct.patterns[idx] = pat
        order.append(by_bytes[key])
    rct.order = order or [0]
    if not rct.patterns:
        rct.patterns[0] = RctPattern()
    return rct


def _src(track: Track, start: int, midi: int) -> Optional[NoteEvent]:
    for n in track.notes:
        if n.start_tick == start and n.midi_note == midi and not n.is_rest:
            return n
    return None


def rct_to_universal(rct: RctSong) -> Song:
    """Flatten the RctSong and quantize back to tick-resolution NoteEvents for
    the .MCS/notation/retrack pipeline. Effects become their nearest-semitone
    tick contour; the noise channel becomes a kind='noise' track."""
    flat = flatten(rct)
    song = Song(title=rct.title, source="rct")
    song.volume_curve = rct.volume_curve
    ticks = flat.total_subs // 4
    for c, ch in enumerate(flat.channels):
        kind = ch.kind
        tr = Track(name=f"CH{c + 1}" if kind == "tone" else "Noise",
                   kind="tone" if kind == "tone" else "noise")
        # per-tick pitch: the value at the tick's first sub-tick
        cur: Optional[Tuple[int, int, int, str]] = None   # (start, midi, vel, wave)
        for t in range(ticks):
            s = t * 4
            p = ch.pitch[s]
            midi = round(p) if p is not None else None
            onset = any(ch.onset[s:s + 4])
            vel = round(ch.vol[s] * 100 / 15) if p is not None else 0
            wave = ch.wave[s]
            if cur is not None and (midi is None or midi != cur[1] or onset):
                tr.add(NoteEvent(start_tick=cur[0], duration_ticks=t - cur[0],
                                 midi_note=cur[1], velocity=cur[2],
                                 waveform=cur[3]))
                cur = None
            if midi is not None and cur is None:
                cur = (t, midi, vel, wave)
        if cur is not None:
            tr.add(NoteEvent(start_tick=cur[0], duration_ticks=ticks - cur[0],
                             midi_note=cur[1], velocity=cur[2], waveform=cur[3]))
        if kind == "noise":
            for n in tr.notes:
                n.duration_ticks = 1                  # noise = per-hit
        if tr.notes:
            majority = max(set(n.waveform for n in tr.notes if n.waveform) or
                           {"square"}, key=lambda w: sum(
                               1 for n in tr.notes if n.waveform == w))
            tr.waveform = majority or "square"
            song.add_track(tr)
    return song
