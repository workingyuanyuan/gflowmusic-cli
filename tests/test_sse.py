from conftest import SAMPLE_SSE

from gflowmusic_cli.sse import decode_sse


def test_real_capture_decodes_in_order():
    events = list(decode_sse(SAMPLE_SSE.splitlines()))
    names = [e.event for e in events]
    assert names[0] == "begin"
    assert names[1] == "conversation_id"
    assert names[-1] == "final"
    assert names.index("complete") < names.index("generated-title") < len(names) - 1
    assert events[1].json() == {"id": "81fb92a9-7a2b-4cde-9303-c4aea6f00a7e"}
    assert events[-1].id == "1796003058147-2"
    returns = [
        e.json()["part"]["content"]
        for e in events
        if e.event == "part"
        and e.json()["part"].get("part_kind") == "tool-return"
        and e.json()["part"].get("tool_name") == "audio__create_song"
    ]
    assert [r["clip_id"][:8] for r in returns] == ["baba55e9", "fd2d7222"]


def test_crlf_comments_and_multiline_data():
    lines = [
        ": keep-alive\r\n",
        "id: abc\r\n",
        "event: part\r\n",
        'data: {"a":\r\n',
        "data: 1}\r\n",
        "\r\n",
        "data:no-space\r\n",
        "\r\n",
    ]
    first, second = list(decode_sse(lines))
    assert (first.id, first.event, first.json()) == ("abc", "part", {"a": 1})
    # the id persists, the event name resets to the default
    assert (second.id, second.event, second.data) == ("abc", "message", "no-space")


def test_block_cut_off_before_its_blank_line_is_dropped():
    lines = ["id: 1", "event: begin", "data: {}", "", "id: 2", "event: part", 'data: {"index": 0']
    events = list(decode_sse(lines))
    assert [e.id for e in events] == ["1"]


def test_non_json_data_is_none():
    (event,) = list(decode_sse(["data: hello", ""]))
    assert event.json() is None
