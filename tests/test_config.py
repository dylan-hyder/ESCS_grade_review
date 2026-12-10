"""config.toml: saving course directors chosen in the app."""


def test_save_course_director_keeps_the_rest_of_the_file(tmp_path):
    import tomllib
    from grade_review.config import save_course_director

    f = tmp_path / "config.toml"
    f.write_bytes(b'[blackboard]\r\nbase_url = "x"  # note\r\n\r\n[course_directors]\r\n# CS210 = "Bolton"\r\n'
                  b'CS471 = "Phan"\r\n\r\n[extra]\r\na = 1\r\n')
    save_course_director(f, "CS499-101", "bo@x.edu")          # new entry, inside the section
    save_course_director(f, "cs 471", ["a@x.edu", "b@x.edu"])  # replaces CS471, not a duplicate
    text = f.read_bytes().decode()
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")   # Windows line endings kept
    assert '# CS210 = "Bolton"' in text and 'base_url = "x"  # note' in text
    raw = tomllib.loads(text)
    assert raw["course_directors"] == {"cs 471": ["a@x.edu", "b@x.edu"], "CS499-101": "bo@x.edu"}
    assert raw["extra"] == {"a": 1}

    g = tmp_path / "bare.toml"
    g.write_text('[blackboard]\nbase_url = "x"\n')
    save_course_director(g, "CS110", "*")                      # no section yet: added
    assert tomllib.loads(g.read_text())["course_directors"] == {"CS110": "*"}


def test_save_course_director_writes_an_inline_table(tmp_path):
    import tomllib
    from grade_review.config import save_course_director

    f = tmp_path / "config.toml"
    f.write_text('[course_directors]\n')
    save_course_director(f, "DS495", {"name": 'Jo "JJ" O\'Neil', "email": "jo@x.edu"})
    assert tomllib.loads(f.read_text())["course_directors"]["DS495"] == {"name": 'Jo "JJ" O\'Neil', "email": "jo@x.edu"}
