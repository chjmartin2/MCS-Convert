"""PERF v3: per-record wave ids + chip-curve level mapping for the DOS side."""

from mcs_convert import dosplayer as D
from mcs_convert import rct as R
from mcs_convert.effects import flatten
from mcs_convert.streams import (_sb_curve_level, _sn_attenuation, build_com,
                                 perf_chunks, spk4_stream, tandy_stream)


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


def test_rcplay_carries_all_eight_banks():
    from mcs_convert import rcplay_dos as RP
    com = RP.build_rcplay()
    for wf in D._SPK4_WAVE_ORDER:
        assert D._sb_wave_bank(wf) in com, wf
