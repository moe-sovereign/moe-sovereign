import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("quillon", ROOT / "benchmarks" / "squad_probes" / "quillon.py")
quillon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(quillon)

EXPECTED = [
    "1", "2", "tick", "4", "tock", "tick", "7", "8", "tick", "tock", "11", "tick", "13", "14", "tick-tock", "49",
]

REFERENCE = """~~ reference solution
craft square(x) => x * x!
cycle n from 1 until 16 <<
  when n remn 15 is 0 <<
    shout("tick-tock")!
  >> otherwise <<
    when n remn 3 is 0 <<
      shout("tick")!
    >> otherwise <<
      when n remn 5 is 0 <<
        shout("tock")!
      >> otherwise <<
        shout(n)!
      >>
    >>
  >>
>>
shout(square(7))!
"""


def test_reference_program_prints_the_expected_lines():
    assert quillon.run(REFERENCE) == EXPECTED
    assert quillon.check(f"Hier:\n```quillon\n{REFERENCE}```\n", EXPECTED)["ok"]


def test_until_is_exclusive_so_sixteen_is_needed_for_fifteen():
    assert quillon.run("cycle i from 1 until 4 << shout(i)! >>") == ["1", "2", "3"]


def test_variables_functions_and_text_join():
    program = 'bind a <- 7!\nrebind a <- a + 3!\ncraft twice(v) => v * 2!\nshout("n=" & twice(a))!\nshout(a divvy 4)!'
    assert quillon.run(program) == ["n=20", "2"]


def test_python_like_code_is_rejected():
    for wrong in ("for i in range(1, 16):\n    print(i)", "x = 5;", "shout(1)", "cycle i from 1 to 5 << >>"):
        assert not quillon.check(wrong, ["1"])["ok"]


def test_wrong_output_and_runaway_loops_fail_cleanly():
    assert not quillon.check(REFERENCE.replace("until 16", "until 15"), EXPECTED)["ok"]
    result = quillon.check("cycle i from 1 until 999999999 << shout(i)! >>", ["1"])
    assert not result["ok"] and "step limit" in result["error"]
