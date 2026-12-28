"""Tests of scripts/repeated_names.py. The wrapper runs them before every check."""

import ast
import textwrap

import pytest
import repeated_names as rn


def _repeats(source):
    return rn.repeats(ast.parse(textwrap.dedent(source)))


@pytest.fixture
def build(tmp_path):
    """Return a function that writes files for a build `b` and gives the data folder."""
    def write(files):
        for name, content in files.items():
            path = tmp_path / "b" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else textwrap.dedent(content).encode())
        return tmp_path
    return write


class TestRepeats:
    def test_1_a_test_defined_twice_in_the_module(self):
        assert _repeats("""
            def test_a(): pass
            def test_b(): pass
            async def test_a(): pass
        """) == [(4, "test_a", 2, "the module")]

    def test_2_each_later_repeat_names_the_first(self):
        assert _repeats("""
            def f(): pass
            def f(): pass
            def f(): pass
        """) == [(3, "f", 2, "the module"), (4, "f", 2, "the module")]

    def test_3_class_scopes_are_their_own(self):
        assert _repeats("""
            def test_a(): pass
            class TestX:
                def test_a(self): pass
                def test_b(self): pass
                def test_b(self): pass
                class Inner:
                    def g(self): pass
                    def g(self): pass
            class TestY:
                def test_b(self): pass
        """) == [(6, "test_b", 5, "class TestX"), (9, "g", 8, "class TestX.Inner")]

    def test_3b_a_repeated_class_is_listed_before_the_repeats_in_its_body(self):
        assert _repeats("""
            class A: pass
            class A:
                def m(self): pass
                def m(self): pass
        """) == [(3, "A", 2, "the module"), (5, "m", 4, "class A")]

    def test_4_a_class_and_a_fixture_count_too(self):
        assert _repeats("""
            import pytest
            @pytest.fixture
            def root(tmp_path): return tmp_path
            class A: pass
            @pytest.fixture
            def root(): return 1
            class A: pass
        """) == [(7, "root", 4, "the module"), (8, "A", 5, "the module")]

    def test_5_purposeful_reuse_is_not_compared(self):
        assert _repeats("""
            import typing
            from functools import singledispatch
            from typing import overload
            class C:
                @property
                def x(self): return 1
                @x.setter
                def x(self, v): pass
                @x.deleter
                def x(self): pass
                @overload
                def m(self, a: int) -> int: ...
                @typing.overload
                def m(self, a: str) -> str: ...
                def m(self, a): return a
            @singledispatch
            def f(a): pass
            @f.register(int)
            def f(a): pass
        """) == []

    def test_5b_the_throwaway_name_is_not_compared(self):
        assert _repeats("""
            @step("1")
            def _(row): pass
            @step("2")
            def _(row): pass
            def __(): pass
            def __(): pass
        """) == [(7, "__", 6, "the module")]

    def test_6_a_purposeful_decorator_does_not_hide_a_plain_repeat(self):
        assert _repeats("""
            class C:
                @property
                def x(self): return 1
                @x.setter
                def x(self, v): pass
                def x(self): return 2
        """) == [(7, "x", 4, "class C")]

    def test_7_branches_and_function_bodies_are_not_compared(self):
        assert _repeats("""
            import sys
            if sys.version_info >= (3, 12):
                def f(): pass
            else:
                def f(): pass
            try:
                def g(): pass
            except ImportError:
                def g(): pass
            def outer():
                def inner(): pass
                def inner(): pass
            def f(): pass
        """) == []

    def test_8_other_decorators_and_assignments(self):
        assert _repeats("""
            import pytest
            x = 1
            def x(): pass
            @pytest.mark.parametrize("a", [1])
            def test_a(a): pass
            @pytest.mark.parametrize("a", [2])
            def test_a(a): pass
        """) == [(8, "test_a", 6, "the module")]


class TestTheReport:
    def test_repeats_are_listed_in_path_order_with_both_lines(self, build, capsys):
        data = build({
            "tests/test_z.py": "def test_a(): pass\ndef test_a(): pass\n",
            "pkg/mod.py": "class K:\n    def m(self): pass\n    def m(self): pass\n",
            "pkg/clean.py": "def f(): pass\n",
        })
        assert rn.main(["x", "b"], data) == 1
        out = capsys.readouterr()
        assert out.out == (
            "pkg/mod.py:3: m is defined again (first at line 2) in class K\n"
            "tests/test_z.py:2: test_a is defined again (first at line 1) in the module\n"
        )
        assert out.err == "3 files read, 2 lines to read\n"

    def test_skipped_folders_are_not_read(self, build, capsys):
        twice = "def f(): pass\ndef f(): pass\n"
        data = build({
            "ok.py": "def f(): pass\n",
            ".venv/lib/a.py": twice, "x/__pycache__/b.py": twice, "node_modules/c.py": twice,
            "venv/d.py": twice, "lib/site-packages/e.py": twice, "data/other/f.py": twice,
        })
        assert rn.main(["x", "b"], data) == 0
        assert capsys.readouterr().err == "1 files read, 0 lines to read\n"

    def test_a_nested_data_folder_is_read(self, build, capsys):
        data = build({"pkg/data/f.py": "def f(): pass\ndef f(): pass\n"})
        assert rn.main(["x", "b"], data) == 1
        assert capsys.readouterr().out.startswith("pkg/data/f.py:2: f is defined again")

    def test_a_file_that_cannot_be_parsed_is_listed_and_the_rest_are_checked(self, build, capsys):
        data = build({"a.py": "def (:\n", "b.py": b"\xff\xfe = 1\n", "c.py": "def f(): pass\ndef f(): pass\n"})
        assert rn.main(["x", "b"], data) == 1
        lines = capsys.readouterr().out.splitlines()
        assert [line.split(":")[0] for line in lines] == ["a.py", "b.py", "c.py"]
        assert "could not be parsed" in lines[0] and "could not be parsed" in lines[1]

    def test_a_missing_build_an_empty_build_and_a_missing_argument_are_errors(self, tmp_path, capsys):
        assert rn.main(["x", "none"], tmp_path) == 2
        (tmp_path / "empty").mkdir()
        assert rn.main(["x", "empty"], tmp_path) == 2
        assert rn.main(["x"], tmp_path) == 2
