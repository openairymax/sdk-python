# SPDX-FileCopyrightText: 2025-2026 SPHARX Ltd.
# SPDX-License-Identifier: AGPL-3.0-or-later OR Apache-2.0

"""SSE 增量解码回归用例：跨字节块中文与末尾帧不丢失。"""

from agentrt.protocol import _SseIncrementalDecoder


def test_incremental_decoder_handles_split_utf8():
    frame = 'data: {"delta":"中文跨块"}\n\n'.encode("utf-8")
    decoder = _SseIncrementalDecoder()
    payloads = []
    for offset in range(0, len(frame), 5):
        payloads.extend(decoder.feed(frame[offset:offset + 5]))
    payloads.extend(decoder.flush())
    assert payloads == ['{"delta":"中文跨块"}']


def test_flush_emits_final_frame_without_blank_line():
    decoder = _SseIncrementalDecoder()
    assert decoder.feed(b"data: tail") == []
    assert decoder.flush() == ["tail"]
