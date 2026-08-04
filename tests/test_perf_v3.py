"""PERF v3: per-record wave ids + chip-curve level mapping for the DOS side."""

from mcs_convert import dosplayer as D
from mcs_convert import rct as R
from mcs_convert.effects import flatten
from mcs_convert.streams import (_sb_curve_level, _sn_attenuation, build_com,
                                 mono_stream, perf_chunks, spk4_stream,
                                 tandy_stream)


def _unpack_record_byte(packed: int):
    """Mirror of the engine's asm decode (_emit_sb_wave_ptr + voice mask)."""
    voice = packed & 0x03
    level = (packed & 0x70) >> 4
    wave = ((packed & 0x0C) >> 2) | ((packed & 0x80) >> 5)
    return voice, level, wave


def test_record_byte_packs_and_unpacks_for_all_combinations():
    for v in range(4):
        for lvl in range(8):
            for wid in range(8):
                packed = ((v & 0x03) | ((wid & 0x03) << 2) |
                          ((lvl & 0x07) << 4) | ((wid & 0x04) << 5))
                assert _unpack_record_byte(packed) == (v, lvl, wid)


def test_v2_records_decode_as_square_bank_zero():
    # old streams: packed = voice | level<<4, wave bits zero
    for v in range(4):
        for lvl in range(8):
            voice, level, wave = _unpack_record_byte(v | (lvl << 4))
            assert (voice, level, wave) == (v, lvl, 0)


def _song(waveform="square", curve="log", vol=0):
    s = R.RctSong(tempo_byte0=0x80, speed=4, volume_curve=curve)
    pat = R.RctPattern(rows=4)
    pat.cell(0, 0).note = R.midi_to_note(60)
    pat.cell(0, 0).inst = 1
    if vol:
        pat.cell(0, 0).vol = vol + 1
    s.patterns = {0: pat}
    s.order = [0]
    s.instruments = {1: R.RctInstrument(waveform=waveform)}
    return s


def _first_record_byte(stream: bytes) -> int:
    i = 0
    while stream[i] == 0:                    # find the first non-empty sub-tick
        i += 1
    return stream[i + 1]


def test_spk4_stream_carries_the_wave_id():
    for wf, want in (("square", 0), ("pulse12", 1), ("triangle", 4),
                     ("nestri", 5), ("saw", 7)):
        stream, _ = spk4_stream(flatten(_song(wf)))
        v, lvl, wid = _unpack_record_byte(_first_record_byte(stream))
        assert (v, wid) == (0, want), wf
        assert lvl > 0


def test_levels_follow_the_song_curve():
    # AY log: level 8 ~0.17 -> SB step 1; NES: ~0.575 -> SB step 4
    assert _sb_curve_level(8, "log") == 1
    assert _sb_curve_level(8, "nes") == 4
    assert _sb_curve_level(15, "log") == _sb_curve_level(15, "nes") == 7
    assert _sb_curve_level(0, "nes") == 0
    # SN attenuation (2 dB/step): AY level 8 ~ -15 dB -> 8; NES ~ -4.8 -> 2
    assert _sn_attenuation(8, "log") == 8
    assert _sn_attenuation(8, "nes") == 2
    assert _sn_attenuation(15, "log") == 0 and _sn_attenuation(0, "log") == 15


def test_tandy_stream_attenuation_is_curve_aware():
    for curve, want in (("log", 8), ("nes", 2)):
        stream, _ = tandy_stream(flatten(_song(curve=curve, vol=8)))
        # find the channel-0 attenuation write (0x90 | att)
        atts = [stream[i + 1] & 0x0F for i in range(len(stream) - 1)
                if stream[i] == D._SN76489 and
                (stream[i + 1] & 0xF0) == 0x90]
        assert atts and atts[0] == want, (curve, atts[:3])


def test_tandy_noise_in_tone_uses_the_sn_noise_generator():
    # an AY-style shape frame that masks its tone must SILENCE the tone voice
    # and drive the SN noise channel (attenuated), not drone a pitched blip
    s = _song(curve="log")
    sh = R.RctShape(fps=50.0)
    sh.seqs["mix"] = R.RctShapeSeq(
        values=[R.SHAPE_MIX_NOISE] * 4, loop=0)      # noise only, tone masked
    sh.seqs["volume"] = R.RctShapeSeq(values=[15, 10, 5, 2], loop=-1)
    s.shapes[1] = sh
    s.instruments[1].shape = 1
    stream, _ = tandy_stream(flatten(s))
    pairs = [(stream[i], stream[i + 1]) for i in range(len(stream) - 1)]
    assert any(p == D._SN76489 and (v & 0xF8) == 0xE0
               for p, v in pairs), "no SN noise latch"
    assert any(p == D._SN76489 and (v & 0xF0) == 0xF0 and v != 0xFF
               for p, v in pairs), "noise never attenuated on"
    # the tone channel must never sound: no channel-0 frequency latch at all
    assert not any(p == D._SN76489 and (v & 0xF0) == 0x80
                   for p, v in pairs), "masked tone still latched a frequency"
    # and the noise viz slot lights up
    assert any(p == (D._VIZ_PORT | 3) and v for p, v in pairs)


def test_perf_chunks_emit_v3_and_parse():
    chunks = perf_chunks(_song("triangle"))
    p = R.parse_perf(chunks[R.PERF_4VOICE])
    assert p["version"] == 3
    v, lvl, wid = _unpack_record_byte(_first_record_byte(p["stream"]))
    assert wid == 4                                  # triangle = canonical id 4


def test_com_build_remaps_ids_onto_a_per_song_bank():
    # a saw-only song: the .COM bank holds ONE wave and the stream ids are 0
    com = build_com(_song("saw"), "4voice", sb=True)
    assert D._sb_wave_bank("saw") in com             # the song's bank present
    assert D._sb_wave_bank("triangle") not in com    # unused waves left out


# ---- the 1-voice arp salience gate ------------------------------------------

def _arp_song(vols=(15, 15), notes=(60, 64), start2=0, shape_mix=None):
    s = R.RctSong(tempo_byte0=0x80, speed=4, volume_curve="log")
    pat = R.RctPattern(rows=8)
    pat.cell(0, 0).note = R.midi_to_note(notes[0])
    pat.cell(0, 0).inst = 1
    pat.cell(0, 0).vol = vols[0] + 1
    pat.cell(start2, 1).note = R.midi_to_note(notes[1])
    pat.cell(start2, 1).inst = 2 if shape_mix else 1
    pat.cell(start2, 1).vol = vols[1] + 1
    s.patterns = {0: pat}
    s.order = [0]
    s.instruments = {1: R.RctInstrument()}
    if shape_mix:
        sh = R.RctShape(fps=50.0)
        sh.seqs["mix"] = R.RctShapeSeq(values=[shape_mix], loop=0)
        s.shapes[1] = sh
        s.instruments[2] = R.RctInstrument(shape=1)
    return s


def _dividers(stream: bytes):
    """All PIT channel-2 divider words written, in order."""
    out, i = [], 0
    while i < len(stream):
        n = stream[i]
        i += 1
        pend = []
        for _ in range(n):
            port, val = stream[i], stream[i + 1]
            i += 2
            if port == 0x42:
                pend.append(val)
        for k in range(0, len(pend) - 1, 2):
            out.append(pend[k] | (pend[k + 1] << 8))
    return out


def test_arp_gate_drops_quiet_decay_tails():
    # AY level 3 is ~-31 dB: far outside the 10 dB window of a level-15 voice
    loud = mono_stream(flatten(_arp_song(vols=(15, 3))), arp=True)[0]
    assert len(set(_dividers(loud))) == 1, "quiet tail entered the carousel"
    both = mono_stream(flatten(_arp_song(vols=(15, 13))), arp=True)[0]
    assert len(set(_dividers(both))) == 2, "a loud chord member was dropped"


def test_arp_gate_drops_noise_masked_frames():
    s = _arp_song(shape_mix=R.SHAPE_MIX_NOISE)       # voice 2: tone masked
    stream = mono_stream(flatten(s), arp=True)[0]
    assert len(set(_dividers(stream))) == 1, "a drum frame entered the carousel"


def test_arp_onset_interrupt_plays_the_attack_first():
    # voice 1 holds C-4 from row 0; voice 2 attacks E-4 at row 2 (sub 8):
    # the attack's pitch must sound on its first slot, not wait its turn
    s = _arp_song(vols=(15, 15), notes=(60, 64), start2=2)
    stream, total, tick_s = mono_stream(flatten(s), arp=True)
    import math
    div_e = round(D._PIT_HZ / (440.0 * 2 ** ((64 - 69) / 12)))
    # walk to the record for sub-tick 8 and take the divider written there
    i = rec = 0
    at_onset = None
    while i < len(stream):
        n = stream[i]
        i += 1
        pend = []
        for _ in range(n):
            port, val = stream[i], stream[i + 1]
            i += 2
            if port == 0x42:
                pend.append(val)
        if rec == 8 and len(pend) >= 2:
            at_onset = pend[0] | (pend[1] << 8)
        rec += 1
    assert at_onset is not None and abs(at_onset - div_e) <= 1, \
        f"onset slot played divider {at_onset}, wanted E-4 {div_e}"


def test_arp_view_is_the_melody_skeleton():
    # ornaments and shape pitch sequences apply in the fidelity view but NOT
    # in the arp view; percussive-shape notes vanish from the arp view
    s = R.RctSong(tempo_byte0=0x80, speed=4)
    pat = R.RctPattern(rows=8)
    pat.cell(0, 0).note = R.midi_to_note(60)         # ornamented melody note
    pat.cell(0, 0).inst = 1
    pat.cell(0, 0).fx, pat.cell(0, 0).param = R.FX_ORNAMENT, 1
    pat.cell(0, 1).note = R.midi_to_note(72)         # a drum-sample note
    pat.cell(0, 1).inst = 2
    pat.cell(0, 2).note = R.midi_to_note(48)         # pitch-sweeping shape
    pat.cell(0, 2).inst = 3
    s.patterns = {0: pat}
    s.order = [0]
    s.ornaments = {1: R.RctOrnament(steps=[0, 12], loop=0, fps=50.0)}
    drum = R.RctShape(fps=50.0)
    drum.seqs["mix"] = R.RctShapeSeq(
        values=[R.SHAPE_MIX_TONE | R.SHAPE_MIX_NOISE] * 3, loop=2)
    drum.seqs["volume"] = R.RctShapeSeq(values=[15, 10, 5], loop=-1)
    sweep = R.RctShape(fps=50.0)
    sweep.seqs["pitch"] = R.RctShapeSeq(values=[0, -1200, -2400], loop=-1)
    s.shapes = {1: drum, 2: sweep}
    s.instruments = {1: R.RctInstrument(),
                     2: R.RctInstrument(shape=1),
                     3: R.RctInstrument(shape=2)}
    fid = flatten(s)
    skel = flatten(s, arp_view=True)
    # fidelity view: ornament cycles, drum sounds, sweep dives
    assert {round(p) for p in fid.channels[0].pitch[:8] if p is not None} == {60, 72}
    assert any(p is not None for p in fid.channels[1].pitch[:8])
    assert min(p for p in fid.channels[2].pitch[:12] if p is not None) < 40
    # arp view: flat melody note, NO drum, NO sweep
    assert {round(p) for p in skel.channels[0].pitch[:8] if p is not None} == {60}
    assert all(p is None for p in skel.channels[1].pitch)
    assert {round(p) for p in skel.channels[2].pitch[:12] if p is not None} == {48}


def test_perf_1voice_stream_uses_the_skeleton():
    # an ornamented note must arp as ONE pitch in the 1-voice PERF stream
    s = R.RctSong(tempo_byte0=0x80, speed=4)
    pat = R.RctPattern(rows=8)
    pat.cell(0, 0).note = R.midi_to_note(60)
    pat.cell(0, 0).inst = 1
    pat.cell(0, 0).fx, pat.cell(0, 0).param = R.FX_ORNAMENT, 1
    s.patterns = {0: pat}
    s.order = [0]
    s.ornaments = {1: R.RctOrnament(steps=[12, 7, 3, 0], loop=0, fps=50.0)}
    s.instruments = {1: R.RctInstrument()}
    p = R.parse_perf(perf_chunks(s)[R.PERF_1VOICE])
    assert len(set(_dividers(p["stream"]))) == 1, "ornament leaked into the arp"


def test_rcplay_carries_all_eight_banks():
    from mcs_convert import rcplay_dos as RP
    com = RP.build_rcplay()
    for wf in D._SPK4_WAVE_ORDER:
        assert D._sb_wave_bank(wf) in com, wf
