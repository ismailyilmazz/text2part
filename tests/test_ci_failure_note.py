from scripts.ci_failure_note import LINES, WIDTH, annotation, tail


def test_the_note_keeps_the_end_of_the_log_on_one_line(tmp_path):
    log = tmp_path / "pytest.log"
    body = [f"line {index} 100%" for index in range(LINES + 20)]
    log.write_text("\n".join(body[:10] + ["Extension modules: " + "x" * 5000] + body[10:] + ["y" * (WIDTH + 50)]))
    note = annotation(tail(log))
    assert note.startswith("::error title=pytest::") and "\n" not in note and "\r" not in note
    assert "Extension modules" not in note and "line 0 " not in note
    assert note.endswith("y" * WIDTH) and "line 79 100%25" in note


def test_a_missing_log_is_reported(tmp_path):
    assert "was not written" in tail(tmp_path / "pytest.log")
