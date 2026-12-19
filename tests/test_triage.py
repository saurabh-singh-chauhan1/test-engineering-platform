from testeng.domain.models import TestCaseResult, Verdict
from testeng.domain.triage import classify_by_rules, raised_in, verify_quote

TEST = "tests/testeng/test_pricing_f.py"


def _r(message, details="", outcome="failed"):
    return TestCaseResult(f"{TEST}::test_x", "test_x", outcome, message=message, details=details)


def _v(result):
    return classify_by_rules(result, test_file=TEST, repo_packages={"shopcart"})


def test_missing_repo_module_is_a_test_bug_but_missing_package_is_environment():
    assert _v(_r("ModuleNotFoundError: No module named 'shopcart.price'")).verdict == Verdict.TEST_BUG
    assert _v(_r("ModuleNotFoundError: No module named 'numpy'")).verdict == Verdict.ENVIRONMENT


def test_wrong_call_signature_and_name_errors_are_test_bugs():
    assert _v(_r("TypeError: f() takes 1 positional argument but 2 were given")).verdict == Verdict.TEST_BUG
    assert _v(_r("NameError: name 'g' is not defined")).verdict == Verdict.TEST_BUG
    assert _v(_r("fixture 'db' not found", outcome="error")).verdict == Verdict.TEST_BUG
    assert _v(_r("PolicyViolation: testeng guard: generated tests may not open network connections")).verdict \
        == Verdict.TEST_BUG


def test_assertion_failures_and_code_exceptions_are_ambiguous():
    assert _v(_r("assert 0 == 5", "tests\\testeng\\test_pricing_f.py:5: in test_x\n    assert f(10) == 5\n"
                                  "E   assert 0 == 5")) is None
    details = ("tests\\testeng\\test_pricing_f.py:7: in test_x\n    f(1)\nsrc\\shopcart\\pricing.py:49: in f\n"
               "    raise ValueError('x')\nE   ValueError: x")
    assert raised_in(details) == "src/shopcart/pricing.py"
    assert _v(_r("ValueError: x", details)) is None
    assert _v(_r("Failed: DID NOT RAISE <class 'ValueError'>")) is None


def test_error_raised_by_the_test_itself_is_a_test_bug():
    details = "tests\\testeng\\test_pricing_f.py:7: in test_x\n    {}['k']\nE   KeyError: 'k'"
    assert _v(_r("KeyError: 'k'", details)).verdict == Verdict.TEST_BUG


def test_verify_quote():
    doc = "Volume discount tier.\n\n    100 or more units get 15% off, 50 or more get 10%, and 10 or more units get 5%."
    assert verify_quote("10 or more units get 5%", [doc])
    assert verify_quote('"10 OR MORE  units get 5%."', [doc])       # case, spacing, quotes and full stop ignored
    assert not verify_quote("11 or more units get 5%", [doc])      # altered quote
    assert not verify_quote("get 5%", [doc])                        # too short to be evidence
