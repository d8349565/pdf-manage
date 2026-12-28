"""Tests for the optional Chinese voice. No audio device or installed model required."""
from struct import pack

import pytest

from app.readaloud import _sentences
from app.speechrhythm import apply_rhythm


def tone(ms, level=5000):
    return pack('<h', level) * (16 * ms)


def quiet(ms):
    return bytes(32 * ms)


@pytest.mark.parametrize('punctuation,expected', [('、', 160), ('，', 270), ('；', 410), ('：', 360)])
def test_only_the_silent_middle_changes(punctuation, expected):
    left, right = tone(650), tone(650, -4000)
    pcm = left + quiet(240) + right
    assert apply_rhythm(pcm, '慢慢来' + punctuation + '别着急', 1.) == left + quiet(expected) + right


def test_faster_speech_shortens_gaps_and_a_soft_syllable_is_not_cut():
    pcm = tone(500) + quiet(220) + tone(500)
    assert apply_rhythm(pcm, '读读、看看', 1.25) == tone(500) + quiet(128) + tone(500)
    soft = tone(500) + quiet(90) + tone(40, 160) + quiet(90) + tone(500)
    assert apply_rhythm(soft, '读读、看看', 1.) == soft


def test_unmatched_or_misplaced_gaps_are_preserved():
    pcm = tone(440) + quiet(270) + tone(440)
    for text in ('看看书', '一、二、三', '读书、看看周围发生了什么新鲜事', 'read, listen'):
        assert apply_rhythm(pcm, text, 1.) == pcm
    assert apply_rhythm(tone(800), '读读、看看', 1.) == tone(800)
    assert apply_rhythm(quiet(450), '一、二。', 1.) == quiet(450)


def test_existing_silence_counts_towards_one_sentence_pause():
    pcm = quiet(140) + tone(630) + quiet(110)
    assert apply_rhythm(pcm, '一起来。', 1.) == pcm + quiet(230)
    assert apply_rhythm(pcm, '一起来。', 1., 'paragraph') == pcm + quiet(470)
    assert apply_rhythm(pcm, '第一章', 1., 'heading') == pcm + quiet(660)
    assert apply_rhythm(pcm, '机关建', 1.) == pcm
    long_tail = tone(500) + quiet(800)
    assert apply_rhythm(long_tail, '一起来。', 1.) == long_tail


def test_heading_and_paragraph_boundaries_do_not_change_spoken_text():
    parts = list(_sentences('阅读计划\n先读书。再讨论。\n欢迎。', []))
    assert [(s.text, s.boundary) for s in parts] == [
        ('阅读计划', 'heading'), ('先读书。', ''), ('再讨论。', 'paragraph'), ('欢迎。', '')]
