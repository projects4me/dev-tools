"""Test-output line patterns shared by `ai test` (tests.py, local runs) and `ai ci-failures` (cifailures.py, CI logs),
so a failure is named the same way in both."""

import re

# "1) Gaia\Tests\SomeTest::testIt": a numbered PHPUnit failure or error, its message on the lines below
PHPUNIT_FAILURE = re.compile(r"^\d+\) (\S+)", re.M)
# "FAIL <case id>": an api-tester case that failed, its assertions on the "  - " lines below
API_FAIL = re.compile(r"^FAIL (\S+)", re.M)
# ember exam prefixes failure names with partition / browser; strip it so names match a plain run
EXAM_PREFIX = re.compile(r"^(?:Exam Partition \d+ - )?(?:Browser Id \d+ - )?")
# Testem's "not ok 340 Chrome 97.0 - [41 ms] - Integration | Component | role/card: it renders"
EMBER_NOT_OK = re.compile(r"^not ok \d+ .*? - (?:\[[^\]]*\] - )?(.*)$", re.M)
# "  12:3  error  message  rule" (ESLint stylish and ember-template-lint's default formatter)
LINT_ERROR = re.compile(r"^\s+(\d+|-):(\d+|-)\s+error\s+(.*?)(?:\s{2,}(\S+))?\s*$")
# node:test (test:lint-rules, test:lint-styles): "not ok 3 - name"
NODE_NOT_OK = re.compile(r"^\s*not ok \d+ - (.*?)\s*$")
